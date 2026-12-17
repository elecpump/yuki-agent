from __future__ import annotations

from pathlib import Path
from dataclasses import replace
import inspect
import math
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import Future
from enum import StrEnum
from typing import TYPE_CHECKING

from yuki.cognition.brain.companion import Companion, PAUSE, WIN
from yuki.cognition.brain.classifier import Emotion
from yuki.cognition.brain.cooldown import CooldownCalculator
from yuki.cognition.brain.decision_contract import (
    DecisionTrace,
    final_reply_payload,
    situation_provenance,
)
from yuki.cognition.brain.local.router import GateRoute, RouterDecision
from yuki.cognition.brain.proactive_controller import ProactiveController
from yuki.cognition.brain.voice_stream import VoiceStream
from yuki.cognition.context.snapshot import ContextSnapshot
from yuki.cognition.desktop_intent import requests_screen
from yuki.cognition.web_intent import requests_web, web_followup
from yuki.cognition.l2.chat import CloudError, DesktopAnalysisUnavailable
from yuki.cognition.l2.failure import L2_UNAVAILABLE_NOTICE, LOOP_HINTS, cloud_failure_hint
from yuki.extensions.turn import SkillTurn
from yuki.logger import get_decision_logger, get_logger
from yuki.topics import Topics

if TYPE_CHECKING:
    from yuki.cognition.brain.soul import SoulStore
    from yuki.cognition.context.store import ResponseState
    from yuki.cognition.l2.proactive import ProactiveAgent

logger = get_logger("yuki.cognition.brain.hub")

CRISIS_FALLBACK_REPLY = (
    "我在。你现在的安全最重要：如果你可能会伤害自己，请立刻联系身边可信任的人，"
    "或拨打当地紧急电话/危机热线。先不要一个人扛着，我们把眼前这一刻撑过去。"
)
COGNITION_AWAKE_SERVICE = "cognition.awake"
COGNITION_CHAT_SERVICE = "cognition.chat"
SOUL_GET_SERVICE = "soul.get"


class _ChatStream:
    def __init__(self, publish: Callable[[dict], None], request_id: str) -> None:
        self._publish = publish
        self._request_id = request_id
        self.sent_text = False

    def emit(self, text: str) -> None:
        payload = {"request_id": self._request_id, "text": text}
        if not text:
            payload["reset"] = True
        self._publish(payload)
        self.sent_text |= bool(text)


def _is_older_frame(candidate: dict, current: dict) -> bool:
    for field in ("frame_ts", "frame_id"):
        earlier, later = candidate.get(field), current.get(field)
        if (
            type(earlier) in (float, int) and type(later) in (float, int)
            and math.isfinite(earlier) and math.isfinite(later) and earlier != later
        ):
            return earlier < later
    return False


class TriggerKind(StrEnum):
    AWAKE = "awake"
    UTTERANCE = "utterance"
    SITUATION = "situation"


class DecisionHub:
    """Coordinate the binary local/cloud decision and publish completed replies."""

    def __init__(
        self,
        bus,
        *,
        memory=None,
        registry=None,
        trace_logger=None,
        bridge=None,
        cloud_setup_hint: str | None = None,
        loop=None,
        context=None,
        projector=None,
        local_router=None,
        local_composer=None,
        local_enabled: bool = False,
        transition_enabled: bool = True,
        periodic=None,
        periodic_interval: int = 0,
        utterance_observers: list[Callable[[str], None]] | None = None,
        proactive_agent: ProactiveAgent | None = None,
        cooldown_calculator: CooldownCalculator | None = None,
        soul_store: SoulStore | None = None,
        companion: Companion | None = None,
        proactive_enabled: bool = True,
        proactive_tick_s: float = 30.0,
        activity_suppress_s: float = 30.0,
        dedup_min_interval_s: float = 30.0,
        silent_hold_s: float = 300.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._bus = bus
        self._memory = memory
        self._registry = registry
        self._trace_logger = trace_logger or get_decision_logger()
        self._bridge = bridge
        self._cloud_setup_hint = cloud_setup_hint
        self._loop = loop or getattr(bridge, "loop", None)
        self._text_loop = loop or getattr(bridge, "text_loop", self._loop)
        self._local_router = local_router
        self._local_composer = local_composer
        self._local_enabled = local_enabled
        self._web_until = 0.0
        self._web_query = ""
        self._decision_lock = threading.Lock()
        self._desktop_runs: dict[str, tuple[str, Future[dict]]] = {}
        self._probe_lock = threading.Lock()
        self._pending_input_ts = 0.0
        self._transition_enabled = bool(transition_enabled)
        self._periodic = list(periodic or [])
        self._periodic_interval = max(0, int(periodic_interval or 0))
        self._utterance_count = 0
        self._periodic_running = False
        self._periodic_pending = 0
        self._periodic_lock = threading.Lock()
        self._utterance_observers = list(utterance_observers or [])
        self._context = None
        self._situation_fast = None
        self._situation_deep = None
        self._context_wrapper = context
        self._projector = projector
        self._cooldown = cooldown_calculator or CooldownCalculator()
        self._clock = clock
        self._companion = companion
        self._proactive = ProactiveController(
            bus,
            proactive_agent,
            self._cooldown,
            trace_logger=self._trace_logger,
            context=context,
            projector=projector,
            soul_store=soul_store,
            companion=companion,
            enabled=proactive_enabled,
            quiet_scene=self._quiet_scene,
            tick_s=proactive_tick_s,
            activity_suppress_s=activity_suppress_s,
            dedup_min_interval_s=dedup_min_interval_s,
            silent_hold_s=silent_hold_s,
            clock=clock,
        )

    def _quiet_scene(self) -> bool:
        skills = getattr(self._registry, "skills", None)
        return bool(skills and skills.scene_status()["quiet"])

    def on_situation_update(self, topic: str, payload: dict) -> None:
        selected = self._select_situation(payload)
        if self._context_wrapper is not None:
            self._context_wrapper.update_situation(selected)
        self._context = selected
        self._proactive.schedule_situation(selected)

    def start(self) -> None:
        self._proactive.start()

    def close(self, timeout_s: float = 1.0) -> None:
        self._proactive.close(timeout_s)

    def set_local_enabled(self, enabled: bool) -> None:
        with self._decision_lock:
            self._local_enabled = bool(enabled)

    def local_enabled(self) -> bool:
        with self._decision_lock:
            return self._local_enabled

    def history_turns(self, limit: int = 50) -> dict:
        if self._context_wrapper is None:
            return {"turns": []}
        turns = (
            turn
            for turn in self._context_wrapper.items()
            if turn.get("source") != "proactive"
        )
        return {
            "turns": [
                {
                    key: turn[key]
                    for key in ("id", "role", "source", "content", "ts")
                }
                for turn in list(turns)[: max(0, int(limit))]
            ]
        }

    def trigger_proactive_tick(self) -> None:
        self._proactive.trigger_tick(self._context)

    def handle_awake_request(self, payload: dict) -> dict:
        return self._handle(TriggerKind.AWAKE, "", publish_reply=False)

    def handle_chat_request(self, payload: dict) -> dict:
        request = payload or {}
        text = str(request.get("text", ""))
        desktop_analysis = request.get("mode") == "desktop_analysis"
        if desktop_analysis and request.get("checkpointed") is True:
            task_id = request.get("task_id")
            if not isinstance(task_id, str) or not task_id.strip():
                raise ValueError("checkpointed desktop analysis requires a task ID")
            return self._handle_checkpointed_desktop(text, task_id)
        stream = None
        if not desktop_analysis and "request_id" in request:
            request_id = request["request_id"]
            if (
                not isinstance(request_id, str) or not 0 < len(request_id) <= 128
                or not request_id.isprintable() or request_id != request_id.strip()
            ):
                raise ValueError("invalid chat request ID")
            stream = _ChatStream(
                lambda payload: self._bus.publish(Topics.CHAT_DELTA, payload), request_id
            )
        return self._handle(
            TriggerKind.UTTERANCE,
            text,
            publish_reply=False,
            desktop_analysis=desktop_analysis,
            stream=stream,
        )

    def on_user_utterance(self, topic: str, payload: dict) -> None:
        self._handle(
            TriggerKind.UTTERANCE,
            payload.get("text", ""),
            publish_reply=True,
            voice_ts=payload.get("ts"),
        )

    def on_user_utterance_probe(self, topic: str, payload: dict) -> None:
        ts = (payload or {}).get("ts")
        if (
            isinstance(ts, bool)
            or not isinstance(ts, (int, float))
            or not math.isfinite(float(ts))
        ):
            logger.warning("ignoring utterance probe without valid timestamp")
            return
        with self._probe_lock:
            self._pending_input_ts = max(self._pending_input_ts, float(ts))
        self._proactive.on_input_probe(float(ts))

    def _handle(
        self,
        trigger: TriggerKind,
        text: str,
        situation: dict | None = None,
        *,
        publish_reply: bool,
        voice_ts: float | None = None,
        desktop_analysis: bool = False,
        stream: _ChatStream | VoiceStream | None = None,
    ) -> dict:
        if trigger == TriggerKind.UTTERANCE:
            self._note_utterance()
            if not desktop_analysis and requests_screen(text):
                skills = getattr(self._registry, "skills", None)
                explicit = skills.select(text) if skills and text.lstrip().startswith("/") else None
                desktop_analysis = explicit is None
        result = self._run_turn(
            trigger,
            text,
            situation,
            publish_reply=publish_reply,
            voice_ts=voice_ts,
            desktop_analysis=desktop_analysis,
            stream=stream,
        )
        if trigger == TriggerKind.UTTERANCE:
            self._notify_utterance_observers(text)
        return result

    def _note_utterance(self) -> None:
        now = self._clock()
        with self._probe_lock:
            self._pending_input_ts = max(self._pending_input_ts, now)
        self._proactive.on_user_utterance(now)

    def _handle_checkpointed_desktop(self, text: str, task_id: str) -> dict:
        self._note_utterance()
        with self._decision_lock:
            if self._context_wrapper is not None:
                saved_reply = self._context_wrapper.completed_reply(task_id, text)
                if saved_reply is not None:
                    return {
                        **saved_reply,
                        "emotion": Emotion.NEUTRAL.value,
                        "spoke": True,
                        "reason": "desktop_analysis",
                    }
            running = self._desktop_runs.get(task_id)
            if running is None:
                future: Future[dict] = Future()
                self._desktop_runs[task_id] = (text, future)
            else:
                running_text, future = running
                if running_text != text:
                    raise ValueError("the request already belongs to a different utterance")
        if running is not None:
            return dict(future.result())

        try:
            result = self._run_turn(
                TriggerKind.UTTERANCE,
                text,
                publish_reply=False,
                desktop_analysis=True,
                desktop_task_id=task_id,
            )
        except BaseException as exc:
            with self._decision_lock:
                del self._desktop_runs[task_id]
                future.set_exception(exc)
            raise
        with self._decision_lock:
            del self._desktop_runs[task_id]
            future.set_result(dict(result))
        self._notify_utterance_observers(text)
        return result

    def _notify_utterance_observers(self, text: str) -> None:
        for observer in self._utterance_observers:
            try:
                observer(text)
            except Exception:
                logger.warning("utterance observer failed", exc_info=True)

    def _run_turn(
        self,
        trigger: TriggerKind,
        text: str,
        situation: dict | None = None,
        *,
        publish_reply: bool,
        voice_ts: float | None = None,
        desktop_analysis: bool = False,
        desktop_task_id: str | None = None,
        stream: _ChatStream | VoiceStream | None = None,
    ) -> dict:
        with self._decision_lock:
            user_turn_id, snapshot, effective_situation = self._prepare_turn(
                trigger, text, situation,
                publish_reply=publish_reply,
                voice_ts=voice_ts,
                desktop_analysis=desktop_analysis,
                desktop_task_id=desktop_task_id,
            )
            if trigger == TriggerKind.UTTERANCE:
                if publish_reply:
                    stream = VoiceStream(
                        lambda part: self._bus.publish(Topics.REPLY, part), self._clock
                    )
                try:
                    result = self._handle_utterance(
                        text,
                        snapshot,
                        effective_situation,
                        publish_reply=publish_reply,
                        desktop_analysis=desktop_analysis,
                        desktop_task_id=desktop_task_id,
                        stream=stream,
                    )
                    if isinstance(stream, VoiceStream) and result is not None:
                        stream.finish(result)
                except Exception:
                    if isinstance(stream, VoiceStream):
                        stream.reset()
                    self._mark_response(user_turn_id, "failed")
                    raise
            else:
                result = self._result("", False, reason="silent", route="silent")
            if result is not None:
                try:
                    return self._finish_turn(
                        trigger, result, user_turn_id, effective_situation,
                        publish_reply=publish_reply,
                        desktop_task_id=desktop_task_id,
                    )
                except Exception:
                    if isinstance(stream, VoiceStream):
                        stream.reset()
                    raise

        try:
            result = self._handle_desktop_analysis(text, task_id=desktop_task_id)
        except Exception:
            with self._decision_lock:
                self._mark_response(user_turn_id, "failed")
            raise
        with self._decision_lock:
            return self._finish_turn(
                trigger, result, user_turn_id, effective_situation,
                publish_reply=publish_reply,
                desktop_task_id=desktop_task_id,
            )

    def _prepare_turn(
        self,
        trigger: TriggerKind,
        text: str,
        situation: dict | None,
        *,
        publish_reply: bool,
        voice_ts: float | None,
        desktop_analysis: bool,
        desktop_task_id: str | None,
    ) -> tuple[int | None, ContextSnapshot, dict | None]:
        user_turn_id = None
        if self._context_wrapper is not None and trigger == TriggerKind.UTTERANCE:
            if desktop_task_id is None:
                user_turn_id = self._context_wrapper.add_user(text)
            else:
                user_turn_id = self._context_wrapper.add_user(text, request_id=desktop_task_id)
            if publish_reply and user_turn_id is not None:
                self._bus.publish(
                    Topics.VOICE_TURN,
                    {
                        "kind": "user",
                        "turn_id": user_turn_id,
                        "reply_to_turn_id": None,
                        "text": text,
                        **({"gesture": "nod"} if self._companion and PAUSE.fullmatch(text.strip())
                           else {}),
                        "ts": voice_ts if isinstance(voice_ts, (int, float)) else self._clock(),
                    },
                )

        snapshot = None
        if self._context_wrapper is not None and self._projector is not None:
            if user_turn_id is None:
                snapshot = self._projector.build(self._context_wrapper)
            else:
                snapshot = self._projector.build(
                    self._context_wrapper,
                    exclude_turn_id=user_turn_id,
                    query=None if desktop_analysis else text,
                )
        effective_situation = situation
        if effective_situation is None:
            effective_situation = (
                getattr(snapshot, "situation", None) if snapshot is not None else self._context
            )
        if snapshot is None:
            snapshot = ContextSnapshot(situation=effective_situation)
        skills = getattr(self._registry, "skills", None)
        if skills and not desktop_analysis:
            effective_situation = skills.current_context(effective_situation)
            snapshot = replace(snapshot, situation=effective_situation)
        return user_turn_id, snapshot, effective_situation

    def _finish_turn(
        self,
        trigger: TriggerKind,
        result: dict,
        user_turn_id: int | None,
        effective_situation: dict | None,
        *,
        publish_reply: bool,
        desktop_task_id: str | None,
    ) -> dict:
        rendered = result["rendered"]
        spoke = result["spoke"]
        emotion = result["emotion"]
        emotion_value = emotion.value if hasattr(emotion, "value") else str(emotion)
        reply_ts = self._clock()
        reply_id = result.get("reply_id")
        if spoke and reply_id is None:
            reply_id = uuid.uuid4().hex

        agent_turn_id = None
        if self._context_wrapper is not None:
            if spoke:
                try:
                    if desktop_task_id is not None:
                        agent_turn_id = self._context_wrapper.add_agent(
                            rendered, reply_to_turn_id=user_turn_id, at=reply_ts,
                        )
                    elif user_turn_id is None:
                        agent_turn_id = self._context_wrapper.add_agent(rendered)
                    else:
                        agent_turn_id = self._context_wrapper.add_agent(
                            rendered,
                            reply_to_turn_id=user_turn_id,
                        )
                except Exception:
                    self._mark_response(user_turn_id, "failed")
                    raise
            elif result["reason"] == "nod":
                self._mark_response(user_turn_id, "completed")
            elif trigger == TriggerKind.UTTERANCE and result["reason"] == "interrupted":
                self._mark_response(user_turn_id, "interrupted")
            elif desktop_task_id is not None:
                self._mark_response(user_turn_id, "failed")

        if spoke and publish_reply:
            if agent_turn_id is not None:
                self._bus.publish(
                    Topics.VOICE_TURN,
                    {
                        "kind": "reply",
                        "turn_id": agent_turn_id,
                        "reply_to_turn_id": user_turn_id,
                        "text": rendered,
                        **({"emotion": emotion_value} if self._companion else {}),
                        "ts": reply_ts,
                    },
                )
            payload = final_reply_payload(rendered, reply_ts, emotion_value, reply_id)
            if "stream_tail" in result:
                payload["stream_tail"] = result["stream_tail"]
            self._bus.publish(Topics.REPLY, payload)

        if trigger == TriggerKind.UTTERANCE:
            self._utterance_count += 1
            if self._periodic_interval > 0 and self._utterance_count % self._periodic_interval == 0:
                self._run_periodic()

        self._trace_logger.info(
            "decision",
            **DecisionTrace(
                ts=self._clock(),
                trigger=trigger.value,
                emotion=emotion_value,
                actions=result["actions"],
                rendered=rendered,
                reason=result["reason"],
                route=result["route"],
                reply_id=reply_id,
                cooldown_state=self._cooldown.snapshot(self._clock()),
                situation_provenance=situation_provenance(effective_situation),
            ).to_dict(),
        )
        return {
            "text": rendered,
            "ts": reply_ts,
            "emotion": emotion_value,
            "spoke": spoke,
            "reason": result["reason"],
            "user_turn_id": user_turn_id,
            "agent_turn_id": agent_turn_id,
        }

    def _mark_response(self, user_turn_id: int | None, state: ResponseState) -> None:
        if user_turn_id is None or self._context_wrapper is None:
            return
        marker = getattr(self._context_wrapper, "mark_response", None)
        if marker is not None:
            marker(user_turn_id, state)

    def _run_periodic(self) -> None:
        with self._periodic_lock:
            self._periodic_pending += 1
            if self._periodic_running:
                return
            self._periodic_running = True

        def worker() -> None:
            while True:
                with self._periodic_lock:
                    if self._periodic_pending <= 0:
                        self._periodic_running = False
                        return
                    self._periodic_pending -= 1
                for callback in self._periodic:
                    try:
                        callback()
                    except Exception:
                        logger.warning("periodic callback failed", exc_info=True)

        threading.Thread(target=worker, daemon=True, name="yuki-periodic").start()

    def _handle_utterance(
        self,
        text: str,
        snapshot: ContextSnapshot,
        situation: dict | None,
        *,
        publish_reply: bool,
        desktop_analysis: bool = False,
        desktop_task_id: str | None = None,
        stream: _ChatStream | VoiceStream | None = None,
    ) -> dict | None:
        decision = None
        if self._local_enabled and self._local_router is not None:
            decision = self._local_router.route(text, snapshot=snapshot, situation=situation)
        if decision is not None:
            self._proactive.apply_polarity(decision.polarity, self._clock())

        if decision is not None and decision.crisis:
            cloud = self._call_cloud(text, snapshot, crisis=True, publish_reply=publish_reply)
            if cloud["failed"] or cloud["interrupted"] or not cloud["spoke"]:
                rendered, spoke = CRISIS_FALLBACK_REPLY, True
            else:
                rendered, spoke = cloud["rendered"], True
            return self._result(
                rendered,
                spoke,
                reason="crisis",
                route=GateRoute.CLOUD,
                emotion=Emotion.SADNESS,
                reply_id=cloud["reply_id"],
            )

        if desktop_analysis:
            # Run checkpointed desktop work after releasing the decision lock.
            if desktop_task_id is not None:
                return None
            return self._handle_desktop_analysis(text, task_id=None)

        if self._companion is not None:
            self._companion.observe(text)
            if publish_reply and PAUSE.fullmatch(text.strip()):
                return self._result("", False, reason="nod", route="silent")
            snapshot = self._companion.project(snapshot, text) or snapshot
            if snapshot.topic_id is not None and not self._companion.commit(snapshot):
                snapshot = replace(snapshot, topic_id=None, companion_hint="")
            if (decision is not None and decision.emotion == "neutral"
                    and WIN.search(text) and self._companion.affect() == "有点高兴"):
                decision = replace(decision, emotion=Emotion.JOY.value)
        if isinstance(stream, VoiceStream) and decision is not None:
            stream.emotion = decision.emotion
        continuing = self._clock() < self._web_until and web_followup(text)
        if continuing:
            snapshot = replace(snapshot, previous_web_query=self._web_query)
        else:
            self._web_query = ""
            self._web_until = 0.0
        use_web = continuing or requests_web(text)
        if use_web:
            self._web_until = self._clock() + 180
            if decision is not None:
                decision = replace(decision, route=GateRoute.CLOUD)
        skills = getattr(self._registry, "skills", None)
        skill = skills.select(text, snapshot.situation, allow_scene=not use_web) if skills else None
        if skill and skill.backend == "local" and decision is None:
            return self._result(
                "这个技能需要启用本地对话模型。", True,
                reason="local_skill_unavailable", route=GateRoute.LOCAL,
            )
        if skill and decision is not None:
            if skill.requires_tools or skill.backend == "cloud":
                decision = replace(decision, route=GateRoute.CLOUD)
            elif (skill.backend == "local" or decision.route == GateRoute.LOCAL
                  or self._bridge is None):
                turn = SkillTurn(skills, skill, float("inf"))
                turn.prepare(text)
                snapshot = replace(snapshot, skill_prompt=turn.instructions,
                                   local_skill_only=skill.backend == "local")
                decision = replace(decision, route=GateRoute.LOCAL)
        if decision is None:
            return self._cloud_or_notice(
                text,
                snapshot,
                reason="cloud",
                publish_reply=publish_reply,
                stream=stream,
            )

        if decision.route == GateRoute.CLOUD:
            return self._cloud_or_notice(
                text,
                snapshot,
                decision=decision,
                reason="cloud",
                emotion=decision.emotion,
                publish_reply=publish_reply,
                stream=stream,
            )
        return self._dispatch_local(
            text,
            snapshot,
            decision,
            publish_reply=publish_reply,
            stream=stream,
        )

    def _handle_desktop_analysis(self, text: str, *, task_id: str | None) -> dict:
        reason = "desktop_analysis"
        if not text.strip():
            reply = "请告诉我你想分析屏幕上的什么。"
        elif self._bridge is None:
            reply = self._cloud_setup_hint or "桌面分析需要启用云端模型。"
            reason = "desktop_analysis_unavailable"
        else:
            try:
                reply = self._bridge.analyze_desktop(text.strip(), task_id=task_id)
            except DesktopAnalysisUnavailable as exc:
                reply = str(exc)
                reason = "desktop_analysis_unavailable"
            except CloudError as exc:
                reply = cloud_failure_hint(exc)
                reason = "desktop_analysis_failed"
            except Exception as exc:
                logger.warning("desktop analysis failed", error_type=type(exc).__name__)
                reply = "这次桌面分析未能完成，请稍后再试。"
                reason = "desktop_analysis_failed"
        spoke = task_id is None or reason == "desktop_analysis"
        return self._result(reply, spoke, reason=reason, route=GateRoute.CLOUD)

    def _dispatch_local(
        self,
        text: str,
        snapshot: ContextSnapshot,
        decision: RouterDecision,
        *,
        publish_reply: bool,
        stream: _ChatStream | VoiceStream | None = None,
    ) -> dict:
        if self._local_composer is None:
            return self._cloud_or_notice(
                text,
                snapshot,
                decision=decision,
                reason="chat_local_failed",
                emotion=decision.emotion,
                publish_reply=publish_reply,
                stream=stream,
            )
        try:
            generate_stream = getattr(self._local_composer, "generate_stream", None)
            if stream is not None and callable(generate_stream):
                parts: list[str] = []
                started = self._clock()
                for delta in generate_stream(text, snapshot=snapshot, memory=self._memory):
                    if isinstance(stream, VoiceStream):
                        with self._probe_lock:
                            interrupted = self._pending_input_ts > started
                        if interrupted:
                            return self._result(
                                "", False, reason="interrupted", route=decision.route,
                                reply_id=stream.reply_id,
                            )
                    visible = delta if parts else delta.lstrip()
                    if visible:
                        stream.emit(visible)
                        parts.append(visible)
                rendered = "".join(parts).rstrip()
            else:
                rendered = self._local_composer.generate(text, snapshot=snapshot, memory=self._memory)
        except Exception as exc:
            if isinstance(stream, _ChatStream) and stream.sent_text:
                raise RuntimeError("文本回复生成中断。") from exc
            if isinstance(stream, VoiceStream):
                already_spoken = stream.sent_text
                stream.reset()
                if already_spoken:
                    return self._result(
                        "本地回复中断了，请再试一次。", True,
                        reason="local_stream_failed", route=decision.route,
                    )
            logger.warning("local reply failed, falling back to cloud", exc_info=True)
            return self._cloud_or_notice(
                text,
                snapshot,
                decision=decision,
                reason="chat_local_failed",
                emotion=decision.emotion,
                publish_reply=publish_reply,
                stream=stream,
            )
        if not rendered:
            return self._cloud_or_notice(
                text,
                snapshot,
                decision=decision,
                reason="chat_local_empty",
                emotion=decision.emotion,
                publish_reply=publish_reply,
                stream=stream,
            )
        return self._result(
            rendered,
            True,
            reason="chat_local",
            route=decision.route,
            emotion=decision.emotion,
        )

    def _cloud_or_notice(
        self,
        text: str,
        snapshot: ContextSnapshot,
        *,
        decision: RouterDecision | None = None,
        reason: str,
        emotion: str = "neutral",
        publish_reply: bool = True,
        stream: _ChatStream | VoiceStream | None = None,
    ) -> dict:
        if snapshot.local_skill_only:
            return self._result(
                "本地模型没能完成这个技能，请检查模型状态后重试。", True,
                reason="local_skill_failed", route=GateRoute.LOCAL,
            )
        cloud = self._call_cloud(text, snapshot, publish_reply=publish_reply, stream=stream)
        if cloud["interrupted"]:
            return self._result(
                "",
                False,
                reason="interrupted",
                route=GateRoute.CLOUD,
                reply_id=cloud["reply_id"],
            )
        if cloud["failed"] or not cloud["spoke"]:
            hint = cloud.get("hint") or L2_UNAVAILABLE_NOTICE
            logger.warning("cloud reply failed", hint=hint, reply_id=cloud["reply_id"])
            if isinstance(stream, _ChatStream) and stream.sent_text:
                raise RuntimeError("文本回复生成中断。" + hint)
            if isinstance(stream, VoiceStream):
                stream.reset()
            return self._result(
                hint,
                True,
                reason="l2_unavailable_fallback",
                route=GateRoute.CLOUD,
                emotion=Emotion.NEUTRAL,
                reply_id=cloud["reply_id"],
            )
        return self._result(
            cloud["rendered"],
            True,
            reason=reason,
            route=GateRoute.CLOUD,
            emotion=emotion,
            reply_id=cloud["reply_id"],
        )

    def _call_cloud(
        self,
        text: str,
        snapshot: ContextSnapshot,
        *,
        crisis: bool = False,
        publish_reply: bool,
        stream: _ChatStream | VoiceStream | None = None,
    ) -> dict:
        loop = self._loop if publish_reply else self._text_loop
        if loop is not None:
            return self._run_cloud_loop(
                loop,
                text,
                snapshot,
                crisis=crisis,
                publish_reply=publish_reply,
                stream=stream,
            )
        rendered, hint = self._try_cloud(text, snapshot)
        return {
            "rendered": rendered,
            "spoke": bool(rendered),
            "failed": not rendered,
            "hint": hint,
            "interrupted": False,
            "reply_id": uuid.uuid4().hex,
        }

    def _run_cloud_loop(
        self,
        loop,
        text: str,
        snapshot: ContextSnapshot,
        *,
        crisis: bool = False,
        publish_reply: bool,
        stream: _ChatStream | VoiceStream | None = None,
    ) -> dict:
        reply_id = stream.reply_id if isinstance(stream, VoiceStream) else uuid.uuid4().hex
        started = self._clock()
        transition_sent = False

        def on_transition(transition: str) -> None:
            nonlocal transition_sent
            transition_sent = True
            self._bus.publish(
                Topics.REPLY,
                {
                    "text": transition,
                    "ts": self._clock(),
                    "emotion": "neutral",
                    "kind": "transition",
                    "reply_id": reply_id,
                },
            )

        def interrupt_check() -> bool:
            with self._probe_lock:
                return self._pending_input_ts > started

        try:
            if isinstance(stream, VoiceStream):
                params = inspect.signature(loop.run).parameters
                if "on_delta" not in params and not any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                ):
                    stream = None  # Legacy voice loops return one complete reply.
            result = loop.run(
                text,
                snapshot,
                self._memory,
                crisis=crisis,
                on_transition=(
                    on_transition if publish_reply and self._transition_enabled else None
                ),
                interrupt_check=interrupt_check if publish_reply else None,
                **({"on_delta": stream.emit} if stream is not None else {}),
            )
            if not crisis and result.get("web_used"):
                self._web_until = self._clock() + 180
                self._web_query = result.get("web_query") or self._web_query
        except Exception as exc:
            return {
                "hint": cloud_failure_hint(exc),
                "rendered": "",
                "spoke": False,
                "failed": True,
                "interrupted": False,
                "reply_id": reply_id,
            }
        if result.get("interrupted"):
            if publish_reply and transition_sent:
                self._bus.publish(
                    Topics.REPLY,
                    {
                        "text": "",
                        "ts": self._clock(),
                        "emotion": "neutral",
                        "kind": "cancel",
                        "reply_id": reply_id,
                    },
                )
            return {
                "rendered": "",
                "spoke": False,
                "failed": False,
                "interrupted": True,
                "reply_id": reply_id,
            }
        reply = (result.get("text") or "").strip()
        failed = bool(result.get("failed")) or not reply
        return {
            "hint": LOOP_HINTS.get(result.get("failure_reason")),
            "rendered": "" if failed else reply,
            "spoke": not failed,
            "failed": failed,
            "interrupted": False,
            "reply_id": reply_id,
        }

    def _try_cloud(
        self, text: str, snapshot: ContextSnapshot | None
    ) -> tuple[str, str | None]:
        if self._bridge is None:
            return "", self._cloud_setup_hint
        try:
            reply = self._bridge.generate(text, snapshot, self._memory)
        except Exception as exc:
            return "", cloud_failure_hint(exc)
        return (reply or "").strip(), None

    def _result(
        self,
        rendered: str,
        spoke: bool,
        *,
        reason: str,
        route,
        emotion: Emotion = Emotion.NEUTRAL,
        actions: list | None = None,
        reply_id: str | None = None,
    ) -> dict:
        return {
            "rendered": rendered,
            "spoke": spoke,
            "reason": reason,
            "route": route.value if hasattr(route, "value") else str(route),
            "emotion": emotion,
            "actions": actions or [],
            "reply_id": reply_id,
        }

    def _select_situation(self, payload: dict) -> dict:
        layer = payload.get("layer")
        if layer == "deep":
            self._situation_deep = dict(payload)
        elif layer == "fast":
            self._situation_fast = dict(payload)
        else:
            self._situation_fast = dict(payload)
            self._situation_deep = None
            return dict(payload)

        fast = self._situation_fast
        deep = self._situation_deep
        if (
            deep is not None
            and not deep.get("degraded")
            and (
                fast is None or (
                    deep.get("source_id") == fast.get("source_id")
                    and not _is_older_frame(deep, fast)
                )
            )
        ):
            return dict(deep)
        if fast is not None:
            return dict(fast)
        return dict(payload)


def build_brain(
    bus,
    *,
    memory=None,
    registry=None,
    config=None,
    bridge=None,
    context=None,
    projector=None,
    periodic=None,
    periodic_interval: int = 0,
    utterance_observers: list[Callable[[str], None]] | None = None,
    local_router=None,
    local_composer=None,
    proactive_agent: ProactiveAgent | None = None,
    cooldown_calculator: CooldownCalculator | None = None,
    soul_store: SoulStore | None = None,
    register_awake_service: bool = True,
) -> DecisionHub:
    from yuki.config import Config

    cfg = config or Config.from_env()
    hub = DecisionHub(
        bus,
        memory=memory,
        registry=registry,
        bridge=bridge,
        cloud_setup_hint=(
            "云端模型未启用，请在配置中开启 cloud.enabled 并重启服务。"
            if not cfg.cloud.enabled
            else "未读取到云端 API 密钥，请配置密钥并重启服务。"
        ),
        context=context,
        projector=projector,
        local_router=local_router,
        local_composer=local_composer,
        local_enabled=cfg.local_brain.enabled,
        transition_enabled=cfg.agent_loop.transition_enabled,
        periodic=periodic,
        periodic_interval=periodic_interval,
        utterance_observers=utterance_observers,
        proactive_agent=proactive_agent,
        cooldown_calculator=cooldown_calculator,
        soul_store=soul_store,
        companion=(
            Companion(memory, Path(getattr(memory, "db_path", None) or cfg.memory.db_path).with_suffix(
                ".callbacks.json"
            ))
            if memory is not None and cfg.persona.companion_voice_enabled
            and cfg.persona_name.casefold() == "yuki" else None
        ),
        proactive_enabled=cfg.brain.proactive_enabled,
        proactive_tick_s=cfg.brain.proactive_tick_s,
        activity_suppress_s=cfg.brain.activity_suppress_s,
        dedup_min_interval_s=cfg.brain.dedup_min_interval_s,
        silent_hold_s=cfg.brain.silent_hold_s,
    )
    if register_awake_service:
        bus.respond(COGNITION_AWAKE_SERVICE, hub.handle_awake_request)
    bus.subscribe(Topics.USER_UTTERANCE, hub.on_user_utterance)
    if cfg.agent_loop.interrupt_enabled:
        bus.subscribe(Topics.USER_UTTERANCE, hub.on_user_utterance_probe)
    bus.subscribe(Topics.SITUATION_UPDATE, hub.on_situation_update)
    return hub
