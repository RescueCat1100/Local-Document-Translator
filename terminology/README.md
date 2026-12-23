# Glossaries

Edit the language-pair JSON files directly. Each contains a list of rules.

Example:
```json
[
  {
    "source": ["South China Sea"],
    "target": "Biển Đông",
    "avoid": ["Biển Nam Trung Hoa", "Biển Nam Trung Quốc"]
  }
]
```

- `source`: actual source-language spellings or phrases that trigger the rule.
- `target`: preferred Vietnamese wording.
- `avoid`: known alternative renderings to correct only when a source phrase is present; use an empty list for prompt guidance alone.
- `exclude` (optional): source phrases that block an ambiguous match.

Save as UTF-8. No restart necessary; the next translation job loads a snapshot.
Longer overlapping phrases win. English/Russian word boundaries are checked;
Chinese matching uses literal phrases. Add relevant Russian case forms manually.
The files contain suggested editorial preferences, not universally mandatory terms.

Preview without AI:
```bash
python -m utils.terminology en vi "The South China Sea" --translation "Biển Nam Trung Quốc"
```

Do not use global substitutions for ambiguous words, political claims, or
source quotations; review translated content where precise terminology matters.
