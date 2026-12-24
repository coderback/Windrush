"use client";

import { useId, useState } from "react";
import Icon from "./ui/Icon";
import { cx } from "./ui/kit";

export interface PickedProject { name: string; reason: string }
export interface ProjectChoiceData { picks: PickedProject[]; others: PickedProject[] }

/** "Canopy: Multi-Entity Xero Command Centre · Xero hackathon" -> "Canopy" */
const short = (name: string) => name.split(/[:·]/)[0].trim() || name;

/**
 * Why each project is on the tailored CV, and a way to swap one. A swap writes the CV again with the projects asked for,
 * so it says so first: edits made since would go.
 */
export default function ProjectChoice({ choice, onSwap }: {
  choice: ProjectChoiceData; onSwap: (names: string[]) => void;
}) {
  const [open, setOpen] = useState(false);
  const [names, setNames] = useState<string[]>(choice.picks.map((p) => p.name));
  const id = useId();
  const all = [...choice.picks, ...choice.others];
  const changed = names.some((n, i) => n !== choice.picks[i].name);

  return (
    <div className="border-b border-track">
      <button type="button" aria-expanded={open} aria-controls={id} onClick={() => setOpen((o) => !o)}
        className="w-full flex items-center gap-2 px-5 py-3 text-left hover:bg-subtle">
        <span className="text-[13px] font-semibold shrink-0">Why these projects</span>
        <span className="text-[12.5px] text-ink-3 truncate min-w-0 flex-1">{choice.picks.map((p) => short(p.name)).join(", ")}</span>
        <Icon name={open ? "chevronUp" : "chevronDown"} size={14} strokeWidth={2} className="text-ink-3 shrink-0" />
      </button>
      {open && (
        <div id={id} className="px-5 pb-4 flex flex-col gap-3">
          {names.map((name, i) => {
            const reason = all.find((p) => p.name === name)?.reason;
            return (
              <div key={i} className="flex flex-col gap-1 min-w-0">
                <select aria-label={`Project ${i + 1}`} value={name}
                  onChange={(e) => setNames(names.map((n, idx) => (idx === i ? e.target.value : n)))}
                  className="w-full sm:max-w-[420px] h-9 px-[10px] border border-border-strong rounded-[9px] bg-surface text-[13px] text-ink focus:outline-none focus:border-accent">
                  {all.filter((p) => p.name === name || !names.includes(p.name))
                    .map((p) => <option key={p.name} value={p.name}>{short(p.name)}</option>)}
                </select>
                {reason && <p className="m-0 text-[13px] leading-[1.5] text-ink-2">{reason}</p>}
              </div>
            );
          })}
          <div className="flex flex-wrap items-center gap-3">
            <button type="button" disabled={!changed} onClick={() => onSwap(names)}
              className={cx("h-8 px-3 rounded-[9px] border border-border-strong text-[12.5px] font-medium bg-surface",
                changed ? "text-ink hover:bg-subtle" : "text-ink-3 opacity-60")}>
              Write the CV with these
            </button>
            <span className="text-[12.5px] text-ink-3">
              {changed ? "This writes the CV again, so edits you've made to it are lost." : "Pick another project to swap one."}
            </span>
          </div>
        </div>
      )}
    </div>
  );
}
