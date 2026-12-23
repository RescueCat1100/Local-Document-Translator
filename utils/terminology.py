"""Editable, source-conditioned terminology for translation, not general censorship."""
from dataclasses import dataclass
from pathlib import Path
import hashlib
import json
import re
import unicodedata

DEFAULT_DIR = Path(__file__).resolve().parents[1] / "terminology"


class TerminologyError(ValueError):
    pass


def _nfc(value):
    return unicodedata.normalize("NFC", value)


def _pattern(phrase, *, cjk=False):
    # Literal phrases, Unicode-aware word boundaries, flexible whitespace.
    body = r"\s+".join(re.escape(part) for part in re.split(r"\s+", phrase))
    return re.compile(body if cjk and any("\u3400" <= ch <= "\u9fff" for ch in phrase) else r"(?<!\w)" + body + r"(?!\w)", re.IGNORECASE)


@dataclass(frozen=True)
class Entry:
    sources: tuple
    target: str
    avoid: tuple
    exclude: tuple


@dataclass(frozen=True)
class Match:
    start: int
    end: int
    surface: str
    entry: Entry


class Terminology:
    """One immutable glossary snapshot for a language pair and a job."""
    def __init__(self, source_lang, target_lang, entries=()):
        self.source_lang, self.target_lang = source_lang, target_lang
        self.entries = tuple(entries)
        data = [dict(source=e.sources, target=e.target, avoid=e.avoid, exclude=e.exclude)
                for e in self.entries]
        self.fingerprint = hashlib.sha256(json.dumps(data, ensure_ascii=False,
                sort_keys=True).encode("utf-8")).hexdigest()
        cjk = source_lang == "zh"
        self._sources = [(e, tuple(_pattern(s,cjk=cjk) for s in e.sources),
                         tuple(_pattern(s,cjk=cjk) for s in e.exclude)) for e in self.entries]
        self._targets = {e: (_pattern(e.target,cjk=target_lang=="zh"),
                            tuple((a,_pattern(a,cjk=target_lang=="zh")) for a in e.avoid))
                         for e in self.entries}

    @classmethod
    def load(cls, source_lang, target_lang, directory=DEFAULT_DIR):
        if source_lang not in {"en","zh","ru","vi"} or target_lang not in {"en","zh","ru","vi"}:
            raise TerminologyError("Unsupported glossary language pair.")
        path = Path(directory) / f"{source_lang}_{target_lang}.json"
        if not path.exists():
            return cls(source_lang,target_lang)
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(data,list):
                raise ValueError("expected a JSON array")
            def phrase(value):
                if not isinstance(value,str) or not value.strip() or "\n" in value or "\r" in value:
                    raise ValueError("phrases must be nonempty single-line strings")
                return _nfc(value.strip())
            def phrases(value):
                if not isinstance(value,list):
                    raise ValueError("source, avoid and exclude must be arrays")
                return tuple(dict.fromkeys(phrase(v) for v in value))
            entries = []
            sources = {}
            aliases = {}
            targets = set()
            for row in data:
                if not isinstance(row,dict) or set(row)-{"source","target","avoid","exclude"}:
                    raise ValueError("unknown entry fields")
                e = Entry(phrases(row["source"]),phrase(row["target"]),
                          phrases(row.get("avoid",[])),phrases(row.get("exclude",[])))
                if not e.sources:
                    raise ValueError("source list cannot be empty")
                for src in e.sources:
                    key = src.casefold()
                    if key in sources:
                        raise ValueError("duplicate source phrase: "+src)
                    sources[key] = e.target
                for alias in e.avoid:
                    key = alias.casefold()
                    if key in aliases and aliases[key] != e.target.casefold():
                        raise ValueError("ambiguous avoided phrase: "+alias)
                    aliases[key] = e.target.casefold()
                targets.add(e.target.casefold())
                entries.append(e)
            if targets & set(aliases):
                raise ValueError("an avoided phrase is also a preferred translation")
            return cls(source_lang,target_lang,entries)
        except (OSError,ValueError,TypeError,KeyError) as error:
            raise TerminologyError(f"Invalid terminology file {path.name}: {error}") from error

    def matches(self, text):
        text = _nfc(text)
        found = []
        for entry, patterns, exclusions in self._sources:
            blocked = [m.span() for p in exclusions for m in p.finditer(text)]
            for p in patterns:
                for m in p.finditer(text):
                    if any(m.start() < end and start < m.end() for start,end in blocked):
                        continue
                    found.append(Match(m.start(),m.end(),m.group(),entry))
        # Longest non-overlapping match wins (then original order).
        selected = []
        for m in sorted(found,key=lambda m:(-(m.end-m.start),m.start)):
            if not any(m.start < x.end and x.start < m.end for x in selected):
                selected.append(m)
        return sorted(selected,key=lambda m:m.start)

    def prompt_prefix(self, source, *, chinese=False):
        pairs = list(dict.fromkeys((" ".join(m.surface.split()),m.entry.target) for m in self.matches(source)))
        if not pairs:
            return ""
        heading = "参考下面的翻译：" if chinese else "Reference the following translations:"
        separator = " 翻译成 " if chinese else " translates to "
        return heading + "\n" + "\n".join(a+separator+b for a,b in pairs) + "\n\n"

    def apply(self, source, translation):
        """Correct explicitly approved aliases only when the source term occurs.
        Report missing preferences rather than guessing or injecting terms.
        """
        matches = self.matches(source)
        if not matches or not isinstance(translation,str):
            return translation, {"matched":0,"corrections":[],"missing":[]}
        # Don't alter normalization for unrelated segments.
        result = _nfc(translation)
        entries = list(dict.fromkeys(m.entry for m in matches))
        corrections = []
        # Match longer aliases first, all on original output to avoid cascades.
        # Already preferred text is protected even when an alias is a substring.
        protected = [m.span() for e in entries for m in self._targets[e][0].finditer(result)]
        candidates = []
        for entry in entries:
            _, aliases = self._targets[entry]
            for alias, pattern in aliases:
                for m in pattern.finditer(result):
                    if any(m.start()<end and start<m.end() for start,end in protected):
                        continue
                    candidates.append((m.start(),m.end(),m.group(),entry.target))
        selected = []
        for candidate in sorted(candidates,key=lambda x:(-(x[1]-x[0]),x[0])):
            start,end,_,_ = candidate
            if not any(start < y[1] and y[0] < end for y in selected):
                selected.append(candidate)
        for start,end,old,target in sorted(selected,reverse=True):
            if old[:1].isupper() and target[:1].islower():
                target = target[:1].upper() + target[1:]
            result = result[:start] + target + result[end:]
            corrections.append({"from":old,"to":target})
        missing = []
        # Check presence per preferred term, not count: languages may naturally
        # refer back using pronouns. Missing terms are review items, not failures.
        for entry in entries:
            preferred,_ = self._targets[entry]
            if not preferred.search(result):
                missing.append({"source":next(m.surface for m in matches if m.entry==entry),
                                "preferred":entry.target})
        return result, {"matched":len(matches),"corrections":corrections,"missing":missing}


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Inspect matching terminology without Ollama")
    parser.add_argument("source_lang")
    parser.add_argument("target_lang")
    parser.add_argument("text")
    parser.add_argument("--translation",help="Optional draft translation to check/correct")
    args = parser.parse_args()
    glossary = Terminology.load(args.source_lang,args.target_lang)
    print(glossary.prompt_prefix(args.text,chinese="zh" in (args.source_lang,args.target_lang))
          or "No matching terms.")
    if args.translation is not None:
        result,report = glossary.apply(args.text,args.translation)
        print(result)
        print(json.dumps(report,ensure_ascii=False,indent=2))
