/**
 * graph code 的品牌标识:一个圆角方块里的三节点循环图
 * (两条实线 + 一条虚线),对应项目本身的 LangGraph 结构 llm_call ⇄ tool_node。
 * 与 frontend/public/favicon.svg 是同一套图形,只是尺寸可调。
 */
export function Logo({ size = 22 }: { size?: number }) {
  return (
    <svg
      className="brand-logo"
      width={size}
      height={size}
      viewBox="0 0 32 32"
      role="img"
      aria-label="graph code"
    >
      <defs>
        <linearGradient
          id="gc-logo"
          x1="4"
          y1="2"
          x2="28"
          y2="30"
          gradientUnits="userSpaceOnUse"
        >
          <stop stopColor="#5b9bff" />
          <stop offset="0.55" stopColor="#2563eb" />
          <stop offset="1" stopColor="#16297a" />
        </linearGradient>
      </defs>
      <rect width="32" height="32" rx="9" fill="url(#gc-logo)" />
      <g
        fill="none"
        stroke="#ffffff"
        strokeWidth="2"
        strokeLinecap="round"
        opacity="0.72"
      >
        <path d="M17.4 10.6 L10.6 20.2" />
        <path d="M11.9 21.4 L21.6 21.1" />
        <path d="M23.2 19.9 L19.4 12.4" strokeDasharray="2.4 2.6" />
      </g>
      <circle cx="17.6" cy="9.2" r="3.4" fill="#ffffff" />
      <circle cx="9.6" cy="22.2" r="2.7" fill="#ffffff" />
      <circle cx="23.6" cy="21.4" r="2.7" fill="#ffffff" />
    </svg>
  );
}
