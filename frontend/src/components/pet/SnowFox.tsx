export function SnowFox({ busy }: { busy: boolean }) {
  return (
    <svg viewBox="0 0 180 160" role="img" aria-label="雪狐 Yuki"
      stroke="#463862" strokeWidth="3" strokeLinejoin="round" strokeLinecap="round">
      <defs>
        <linearGradient id="fur" x2="0" y2="1">
          <stop stopColor="white" />
          <stop offset=".7" stopColor="#f6f4ff" />
          <stop offset="1" stopColor="#c8bcec" />
        </linearGradient>
      </defs>
      <ellipse cx="92" cy="147" rx="60" ry="8" fill="#25194544" stroke="none" />
      <g className="fox-tail">
        <path fill="#afa0ee" d="M94 136Q108 107 132 107Q154 106 157 77C193 123 150 161 94 136Z"/>
        <path fill="url(#fur)" d="M157 77Q154 106 132 107L145 112L141 119L154 117L165 126Q180 103 157 77Z"/>
      </g>
      <path fill="url(#fur)" d="M58 96Q29 153 74 144Q85 148 98 144Q139 152 111 96Z"/>
      <path fill="url(#fur)" d="M75 128Q76 148 65 147Q51 147 59 131M95 128Q94 148 105 147Q119 147 111 131"/>
      <path fill="#8862e8" d="M51 96Q84 106 119 96L116 112L132 125L119 134L105 115Q77 122 52 110Z"/>
      <circle cx="85" cy="117" r="7" fill="#ffcf69"/>
      <g className={busy ? "fox-head busy" : "fox-head"}>
        <path fill="url(#fur)" d="M30 60Q17 30 26 7Q46 10 62 33Q72 29 81 30L76 22Q90 22 96 31L109 33Q127 10 145 7Q153 31 140 60L150 73L143 74L151 82Q135 109 85 109Q35 109 19 82L27 74L20 73Z"/>
        <path fill="#ffbad2" stroke="none" d="M35 49Q29 34 32 19Q44 25 51 37ZM135 49Q141 34 138 19Q126 25 119 37Z"/>
        {[54, 116].map(x => <g key={x}>
          <ellipse cx={x} cy="72" rx="8" ry="12" fill="#382d58" className="fox-eye"/>
          <ellipse cx={x} cy="78" rx="5" ry="4" fill="#9878df" stroke="none" className="fox-eye"/>
          <circle cx={x-2} cy="67" r="3" stroke="none" fill="white" className="fox-eye"/>
          <ellipse cx={x < 85 ? 41 : 129} cy="86" rx="9" ry="4" fill="#ffaec2" stroke="none"/>
        </g>)}
        <path d="M77 85Q81 91 85 84Q89 91 93 85" fill="none"/>
        <path d="M82 79H88L85 82Z" fill="#463862"/>
        <path d="M128 32L132 41L141 44L132 48L128 57L124 48L115 44L124 41Z" fill="#ffe291"/>
      </g>
    </svg>
  );
}
