"use client";
// BUSINESS_LOGIC.md AY — a PhD student's course lists (Course Registration and PPW) hold Master's (PG) and PhD courses.
// They are kept apart in two tabs so the student can tell them apart. Master's students never get PhD courses, so
// the tabs only appear when a list really contains both levels.
const LABEL: Record<string, string> = { PG: "Master's courses", PhD: "PhD courses", UG: "UG courses" };
const ORDER = ["PhD", "PG", "UG"];

export const hasLevelTabs = (levels: (string | null | undefined)[]) => new Set(levels.filter(Boolean)).size > 1;

export function CourseLevelTabs({ levels, active, onChange, counts }: {
  levels: (string | null | undefined)[]; active: string; onChange: (level: string) => void; counts: Record<string, number>;
}) {
  const tabs = ORDER.filter((l) => levels.includes(l));
  return (
    <div role="tablist" aria-label="Course level" className="flex gap-2">
      {tabs.map((l) => (
        <button key={l} role="tab" aria-selected={active === l} onClick={() => onChange(l)}
          className={`px-4 py-2 rounded-xl text-sm font-semibold border ${active === l ? "bg-[#0D6E6E] text-white border-[#0D6E6E]" : "bg-white text-gray-700 border-gray-300 hover:bg-gray-50"}`}>
          {LABEL[l] ?? l} <span className="opacity-75">({counts[l] ?? 0})</span>
        </button>
      ))}
    </div>
  );
}
