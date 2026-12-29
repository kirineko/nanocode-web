export type TextPart = { kind: "text"; text: string };

export type ToolPart = {
  kind: "tool";
  id: string;
  name: string;
  args: Record<string, unknown>;
  result?: string;
  running: boolean;
};

export type Part = TextPart | ToolPart;

export type Turn = {
  role: "user" | "assistant";
  parts: Part[];
};

export type Health = {
  ok: boolean;
  model: string;
  cwd: string;
  has_api_key: boolean;
};
