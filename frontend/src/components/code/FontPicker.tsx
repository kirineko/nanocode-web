import { useRef, useState } from "react";

import { FONT_FAMILIES, FONT_SIZES, FONT_WEIGHTS } from "./theme";
import type { CodeFont } from "./theme";
import { useDismiss } from "./useDismiss";

type Props = {
  font: CodeFont;
  onChange: (font: CodeFont) => void;
};

type SegmentProps<T extends string> = {
  label: string;
  items: readonly { id: T; label: string }[];
  value: T;
  onChange: (value: T) => void;
};

function Segment<T extends string>({ label, items, value, onChange }: SegmentProps<T>) {
  return (
    <div className="code-segment" role="radiogroup" aria-label={label}>
      {items.map((item) => (
        <button
          type="button"
          key={item.id}
          role="radio"
          aria-checked={item.id === value}
          onClick={() => onChange(item.id)}
        >
          {item.label}
        </button>
      ))}
    </div>
  );
}

export function FontPicker({ font, onChange }: Props) {
  const [open, setOpen] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);
  useDismiss(open, () => setOpen(false), rootRef);
  const step = FONT_SIZES.indexOf(font.size);
  const resize = (next: number) => onChange({ ...font, size: FONT_SIZES[next] });

  return (
    <div className="code-font" ref={rootRef}>
      <button
        type="button"
        className="code-text-btn"
        aria-haspopup="dialog"
        aria-expanded={open}
        onClick={() => setOpen(!open)}
        title="字体、字号和粗细"
      >
        字体
      </button>
      {open && (
        <div className="code-font-menu" role="dialog" aria-label="代码字体">
          <span>字体</span>
          <Segment
            label="字体"
            items={FONT_FAMILIES}
            value={font.family}
            onChange={(family) => onChange({ ...font, family })}
          />
          <span>字号</span>
          <div className="code-stepper" role="group" aria-label="字号">
            <button type="button" aria-label="缩小字号" disabled={step <= 0} onClick={() => resize(step - 1)}>
              −
            </button>
            <output>{font.size}</output>
            <button
              type="button"
              aria-label="放大字号"
              disabled={step >= FONT_SIZES.length - 1}
              onClick={() => resize(step + 1)}
            >
              +
            </button>
          </div>
          <span>粗细</span>
          <Segment
            label="粗细"
            items={FONT_WEIGHTS}
            value={font.weight}
            onChange={(weight) => onChange({ ...font, weight })}
          />
        </div>
      )}
    </div>
  );
}
