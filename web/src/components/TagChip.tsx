import type { Facet } from "@/lib/api";

export const FACET_LABEL: Record<Facet, string> = {
  environment: "Environment",
  action: "Action",
  object: "Object",
};

const COLORS: Record<Facet, { on: string; off: string }> = {
  environment: {
    on: "bg-teal-600 text-white border-teal-600",
    off: "bg-teal-50 text-teal-800 border-teal-200",
  },
  action: {
    on: "bg-violet-600 text-white border-violet-600",
    off: "bg-violet-50 text-violet-800 border-violet-200",
  },
  object: {
    on: "bg-orange-600 text-white border-orange-600",
    off: "bg-orange-50 text-orange-800 border-orange-200",
  },
};

export default function TagChip({
  facet,
  label,
  active = false,
  onClick,
  title,
}: {
  facet: Facet;
  label: string;
  active?: boolean;
  onClick?: () => void;
  title?: string;
}) {
  const cls = `inline-flex items-center rounded-full border px-2 py-0.5 text-xs ${
    active ? COLORS[facet].on : COLORS[facet].off
  }`;
  return onClick ? (
    <button type="button" onClick={onClick} className={`${cls} hover:opacity-80`} title={title}>
      {label}
    </button>
  ) : (
    <span className={cls} title={title}>
      {label}
    </span>
  );
}
