from models.hunyuan import HunyuanTranslator

translator = HunyuanTranslator(
    source_lang="en",
    target_lang="vi",
    model_size="1.8B",
    quantization="Q8_0"
)

text = """
Summary

Seablite is a marine resource and commodity naturally found in coastal regions of Thailand. Seablite has many uses in medicine, cosmetics, and food production, and count as a new agricultural material. Despite an extensive literature study, there are no study to perform research on seablite smart cultivating system. This research intends to study seablites then migrate them from intertidal zone to plant in lowland/highland areas, and to understand the essential seablite growth factors prepared for solving climate change. We developed a new digital agriculture techniques and digital agriculture devices to examine seablites. The selected study area is Samut Sakhon. There are eight subdistricts have been studied, and only seven were found seablite origins to construct the digital illustrative maps of seablite origins; seven bags of seablite samples were extracted sodium chloride to further predict quality of soil salinity. Seablite digital database was created to help guild seablite cultivation, and geographical locations of seablite origins were recoded for food logistics tracking system. Saline soil, saline water, pH, moisture, air temperature, and sunlight directly involved seablite development. We can manage these parameters to overcome climate change and construct seablite farming precision system. Artificial intelligence (AI) was used to predict the future growth of seablite. It is noteworthy to add that this research findings reveal the new knowledge and education for cultivating seablite; climate for growing seablite can be planed and managed, and seablite productivity in Samut Sakhon was improved.

"""

chunks = translator.split_text(text)

print("Total tokens:", translator.count_tokens(text))
print("Total chunks:", len(chunks))

for i, chunk in enumerate(chunks):
    print(f"Chunk {i}: {translator.count_tokens(chunk)} tokens")

print("\nTranslation:")
print(translator.translate(text))