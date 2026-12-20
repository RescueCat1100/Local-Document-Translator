from document.processor import DocumentProcessor

processor = DocumentProcessor("input.docx")

texts = processor.extract()

for i, text in enumerate(texts):
    print(f"Segment {i}: {text}")

print("Total segments:", len(texts))
print("Skipped:", processor.skipped_paragraphs)

# Simulate translation
translations = [
    f"[TEST {i}] {text}"
    for i, text in enumerate(texts)
]

processor.inject(translations)

processor.save("output/test.docx")