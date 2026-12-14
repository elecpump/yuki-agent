"""Optional CUDA graph for the single-token CosyVoice 3 Qwen2 decode loop."""

import threading
from weakref import WeakMethod


def install_decode_graph(llm, fp16: bool) -> None:
    import torch
    from transformers import StaticCache

    encoder = llm.llm
    backbone = encoder.model.model
    weight = llm.speech_embedding.weight
    limit = 2048
    if weight.device.type != "cuda" or backbone.config.model_type != "qwen2":
        return
    if backbone.config._attn_implementation != "sdpa":
        return

    state = StaticCache(config=backbone.config, max_cache_len=limit)
    graph = torch.cuda.CUDAGraph()
    stream = torch.cuda.Stream(device=weight.device)
    stream.wait_stream(torch.cuda.current_stream())
    with torch.cuda.stream(stream), torch.inference_mode(), torch.autocast("cuda", enabled=fp16):
        dtype = torch.float16 if fp16 else weight.dtype
        token = weight[:1].to(dtype=dtype, copy=True).unsqueeze(0)
        positions = torch.arange(limit, device=weight.device)

        def decode():
            # Keep position and mask on device so each replay sees the current length.
            position = state.layers[0].cumulative_length.reshape(1, 1)
            mask = (positions <= position).view(1, 1, 1, limit)
            return backbone(
                inputs_embeds=token, past_key_values=state, use_cache=True,
                position_ids=position, attention_mask={"full_attention": mask},
            ).last_hidden_state

        backbone(inputs_embeds=token, past_key_values=state, use_cache=True)
        for _ in range(3):
            decode()
        with torch.cuda.graph(graph, stream=stream, capture_error_mode="thread_local"):
            output = decode()
        # Check replay against eager execution before exposing it to the SDK thread.
        state.reset()
        expected = decode()
        state.reset()
        graph.replay()
        torch.testing.assert_close(output, expected, rtol=0.01, atol=0.01)
    stream.synchronize()

    def step(xs, masks, cache=None):
        if cache is None:
            state.reset()
            out = backbone(inputs_embeds=xs.to(token.dtype), past_key_values=state, use_cache=True)
            return out.last_hidden_state, state
        token.copy_(xs)
        graph.replay()
        return output, state


    _install_step(llm, step, limit)


def _install_step(llm, step, limit: int) -> None:
    # The SDK runs each utterance on its own thread. Serialize access to the
    # captured buffers and leave overlong sequences on the dynamic cache path.
    encoder = llm.llm
    wrapper = WeakMethod(llm.inference_wrapper)
    original_step = encoder.forward_one_step
    lock = threading.Lock()

    def generate(lm_input, sampling, min_len, max_len, uuid):
        with lock:
            original = wrapper()
            if lm_input.shape[0] != 1 or lm_input.shape[1] + max_len > limit:
                yield from original(lm_input, sampling, min_len, max_len, uuid)
                return
            encoder.forward_one_step = step
            try:
                yield from original(lm_input, sampling, min_len, max_len, uuid)
            finally:
                encoder.forward_one_step = original_step

    llm.inference_wrapper = generate
