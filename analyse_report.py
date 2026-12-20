import json
from collections import Counter

with open(
    "output/formatting_report.json",
    encoding="utf-8"
) as f:
    report = json.load(f)

unresolved = report["unresolved"]

print("Total unresolved:", len(unresolved))

print("\nFailure reasons:")

for reason, count in Counter(
    item["reason"] for item in unresolved
).most_common():
    print(f"{reason}: {count}")

print("\nExample failures:")

for item in unresolved[:30]:
    print(
        f"Source: {item['source_phrase']!r}\n"
        f"Anchor: {item['translated_anchor']!r}\n"
        f"Reason: {item['reason']}\n"
    )