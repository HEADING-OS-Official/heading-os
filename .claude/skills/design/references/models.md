# Design Engine - Replicate Model Reference

Consumed by: `.claude/skills/design/SKILL.md`
Last Updated: 2026-12-07

---

## Generation Models

### Recraft V4 Family (Design-First)

| Alias | Replicate ID | Cost | Output | Best For |
|---|---|---|---|---|
| `recraft-v4` | `recraft-ai/recraft-v4` | ~$0.04 | Raster (PNG) | Illustrations, brand assets, editorial imagery |
| `recraft-v4-svg` | `recraft-ai/recraft-v4-svg` | ~$0.08 | Native SVG | Logos, icons, vector graphics |
| `recraft-v4-pro` | `recraft-ai/recraft-v4-pro` | ~$0.25 | Raster (2048x2048) | Production-quality, high-resolution |
| `recraft-v4-pro-svg` | `recraft-ai/recraft-v4-pro-svg` | ~$0.30 | Native SVG (high-res) | Production logos, detailed vector |

- Input: `prompt`, `size` (WxH), `style` (optional)

### FLUX Family (Black Forest Labs)

| Alias | Replicate ID | Cost | Speed | Best For |
|---|---|---|---|---|
| `flux-2-pro` | `black-forest-labs/flux-2-pro` | ~$0.055 | ~6s | Photorealism, multi-reference, hex-color accuracy |
| `flux-schnell` | `black-forest-labs/flux-schnell` | ~$0.003 | <1s | Fast drafts, concept iteration, previews |

- Input: `prompt`, `aspect_ratio`, `num_outputs`, `output_format`, `seed`

### Ideogram V3 Family (Text Specialist)

| Alias | Replicate ID | Cost | Speed | Best For |
|---|---|---|---|---|
| `ideogram-v3` | `ideogram-ai/ideogram-v3-quality` | ~$0.09 | Moderate | Text-heavy graphics, posters, banners |
| `ideogram-v3-turbo` | `ideogram-ai/ideogram-v3-turbo` | ~$0.03 | Fast | Quick text-in-image drafts |

- Input: `prompt`, `width`, `height`, `style_type`, `magic_prompt_option`

### Nano Banana Family (Google)

| Alias | Replicate ID | Cost | Speed | Best For |
|---|---|---|---|---|
| `banana` | `google/nano-banana-2` | ~$0.04 | ~5-10s | General purpose, text rendering, infographics |
| `banana-pro` | `google/nano-banana-pro` | ~$0.134 | Moderate | Multi-image compositing (up to 14 refs) |

- Input: `prompt`, `aspect_ratio`, `num_outputs`, `output_format`, `seed`

---

## Editing Models

| Alias | Replicate ID | Cost | Best For |
|---|---|---|---|
| `kontext` | `black-forest-labs/flux-kontext-pro` | per-compute | Natural language image editing ("remove the text", "change color to blue") |
| `fill` | `black-forest-labs/flux-fill-pro` | per-compute | Inpainting (fill masked areas) and outpainting (extend image borders) |
| `depth` | `black-forest-labs/flux-depth-pro` | per-compute | Structure-preserving edits (retexture while maintaining depth) |
| `canny` | `black-forest-labs/flux-canny-pro` | per-compute | Edge-guided generation (maintain layout, change content) |

- All editing models require an input image (uploaded via Replicate file API)
- `kontext` is the most versatile - handles most editing tasks via natural language
- `fill` requires a mask image in addition to the source image
- Input: `image` (URL), `prompt`, optional `mask` (for fill)

---

## Post-Processing Models

| Alias | Replicate ID | Cost | Best For |
|---|---|---|---|
| `crisp-upscale` | `recraft-ai/recraft-crisp-upscale` | per-compute | Sharp print-quality upscaling (web and print) |
| `esrgan` | `nightmareai/real-esrgan` | per-compute | Fast bulk upscaling (87M+ runs on Replicate) |
| `eraser` | `bria/eraser` | per-compute | Background and object removal with visual continuity |

- `crisp-upscale` designed specifically for design assets (sharper than ESRGAN for graphics)
- `esrgan` better for photographs and natural images
- `eraser` produces clean cutouts suitable for compositing
- Input: `image` (URL), optional `scale` (for upscalers)

---

## Troubleshooting

**"REPLICATE_API_TOKEN not found"**
Add to workspace `.env` file: `REPLICATE_API_TOKEN=r8_your_token_here`
Get a token at: https://replicate.com/account/api-tokens

**Model not found or deprecated**
Replicate occasionally renames or removes models. Update the model ID in the `MODELS` dict in `scripts/design-engine.py`. The user-facing alias stays stable.

**Generation timeout**
Default timeout is 120 seconds. Some models (especially pro variants and upscalers) may need longer for large images. The script polls every 2 seconds.

**SVG output is raster-traced**
Only `recraft-v4-svg` and `recraft-v4-pro-svg` produce native vector SVG. Other models output raster images regardless of file extension.
