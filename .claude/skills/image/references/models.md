# Image Generation Model Reference

Consumed by: `.claude/skills/image/references/generate.md` (mode `generate` of `/image`), section "Model Selection", when choosing between `--model banana` and `--model flux-max`.

## Available Models on Replicate

### Nano Banana 2 (Default)
- **CLI flag:** `--model banana`
- **Replicate ID:** `google/nano-banana-2`
- **Speed:** ~5-10 seconds per image
- **Cost:** Flash-level pricing
- **Best for:** General-purpose image generation, text in images, logos, typography, infographics, branded visuals, data visualizations
- **Key advantage:** Combines the visual quality of Nano Banana Pro with Flash-level speed. Best-in-class text rendering, crisp and readable across multiple languages. Supports up to 14 reference images for style transfer and composition. Resolutions from 512px to 4K.
- **Notes:** Built on Google Gemini 3.1 Flash Image. Faster than Nano Banana Pro while maintaining high quality. Strong at world knowledge, creative design, and complex prompts. This is the default model.

### FLUX.2 [max]
- **CLI flag:** `--model flux-max`
- **Replicate ID:** `black-forest-labs/flux-2-max`
- **Speed:** ~15-20 seconds per image
- **Cost:** ~$0.05 per image
- **Best for:** Top-tier photorealism, complex scene composition, multi-reference editing, maximum image fidelity
- **Key advantage:** Highest quality Flux model with superior prompt adherence, editing consistency, and multi-reference support. Best hit/miss ratio for complex edits.
- **Notes:** Black Forest Labs' flagship model. Use when you need maximum photorealism or are doing complex image editing with multiple references.
