import { ChevronDown, Info } from "lucide-react";
import { useState } from "react";
import type { AutoTestRunDetail } from "../../shared/types";
import type { Copy } from "./autoTestLabels";

const sourcePrefix = "Source reference only. Deployment revision not verified for ";

// Only group explicit references. Free-form notes are not test verdicts.
function groupNotes({ gaps, criteria, revisions }: AutoTestRunDetail) {
  const linkedNotes: string[] = [];
  const runNotes: string[] = [];
  const sourceNotes: string[] = [];
  for (const text of gaps) {
    if (criteria.some(({ id }) => text.startsWith(id + "：") || text.startsWith(id + ":"))) {
      linkedNotes.push(text);
    } else if (text.startsWith(sourcePrefix) || revisions.some(({ repository }) => text.startsWith(repository + " "))) {
      sourceNotes.push(text);
    } else {
      runNotes.push(text);
    }
  }
  return { linkedNotes, runNotes, sourceNotes };
}

const sections = ["linkedNotes", "runNotes", "sourceNotes"] as const;
type Section = (typeof sections)[number];

export function TestNotes({ detail, copy }: { detail: AutoTestRunDetail; copy: Copy }): React.JSX.Element {
  const notes = groupNotes(detail);
  const groups = sections.filter(key => notes[key].length);
  const [selection, setExpanded] = useState<Section[]>();
  const expanded = selection ?? groups.slice(0, 1);
  const allOpen = groups.every(key => expanded.includes(key));

  return <div className="auto-test-notes-list">
    <div className="auto-test-notes-intro">
      <Info size={15} aria-hidden="true" />
      <span>{detail.status === "running" ? copy.notesLive : copy.notesFinal}</span>
      {groups.length > 1 && <button type="button" onClick={() => setExpanded(allOpen ? [] : groups)}>
        {allOpen ? copy.collapseNotes : copy.expandNotes}
      </button>}
    </div>
    {groups.map(key => {
      const open = expanded.includes(key);
      return <section key={key}>
        <h3><button type="button" aria-expanded={open} aria-controls={`auto-test-notes-${key}`}
          onClick={() => setExpanded(open ? expanded.filter(id => id !== key) : [...expanded, key])}>
          {copy[key]}<span className="auto-test-count">{notes[key].length}</span>
          <ChevronDown size={16} aria-hidden="true" />
        </button></h3>
        <ul hidden={!open} id={`auto-test-notes-${key}`}>
          {notes[key].map((text, index) => <li key={index}>
            {text.startsWith(sourcePrefix)
              ? <span title={text}>{text.slice(sourcePrefix.length)} · {copy.versionUnverified}</span>
              : text}
          </li>)}
        </ul>
      </section>;
    })}
  </div>;
}
