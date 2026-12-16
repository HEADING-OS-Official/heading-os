# The local models file: one place to choose every local model

This guide explains the local models file: why HEADING OS has it, which features read which part of it, how to create it, and how to make the workspace use it. Read it when you install HEADING OS, and again whenever you want to try another local model.

A few words you will see below:

- **Local model** means an AI model that runs on your own machine or your own server, on a local model server such as Lemonade Server or Ollama. Nothing you send it leaves your network.
- **Model server** means the program that loads local models and answers requests for them. Each model it offers has a name, for example `bge-m3`.
- **Slot** means one numbered entry in the file, from 1 to 13. Each feature that uses a local model reads one slot.
- **The engine** is the HEADING OS code folder, `<target>/engine`. **The data repository** is your private folder beside it, `<target>/data`. The installer's default `<target>` is `~/HeadingOS`. See `INSTALL.md`.

Run engine commands from the engine folder:

```bash
cd <target>/engine
```

---

## 1. Why HEADING OS needs it

Several HEADING OS features call a local model: the memory index that powers `/recall`, the commitments scan, the session summaries, meeting transcription and meeting analysis. Before this file existed, each feature carried its own model name inside its code. Trying a new model meant finding every place that named the old one and changing code.

The local models file puts all of those names in one place. To try another model you change one line in one file, and no code changes. The next run of each feature picks the new name up by itself.

The file is yours, not the engine's. Which models you run, and which trial you are in the middle of, is private to you, so the file lives in your data repository. The engine ships only an empty template, `scripts/local-models.example.yaml`, with the field names and the explanations and no model names.

## 2. What the file looks like

The file is YAML. It has one map, `slots`, with thirteen entries numbered 1 to 13. Each entry has up to four fields:

| Field | Required | What it means |
|---|---|---|
| `id` | yes, for the slot to be used | The model name exactly as your model server lists it. |
| `role` | no | A short label, printed by the check command. No feature reads it. |
| `thinking` | no | `true` or `false`. Sets thinking on or off for every chat request built for that slot. Leave it out and each feature sends what it always sent. A chat request to an OpenAI-compatible local model server, such as Lemonade Server, that does not switch thinking off also asks the model for a low reasoning effort; that level is fixed in the engine and is not a field of this file. |
| `note` | no | Your own history: which model this replaced, when a trial ends. No feature reads it. |

All thirteen slots stay in the file even when empty, with `id: ""`, so you can always see which ones are free.

The file explains itself: a block of comments at the top repeats the rules in this guide, and a short comment above each used slot says what runs on it.

## 3. Which feature reads which slot

| Slot | Role | Read by |
|---|---|---|
| 1 | Main LLM | The commitments scan, and through it meeting-loop, market-pulse and weekly-review-draft; the session summaries of chronicle (every caller of `generation_model()` in `scripts/utils/inference_host.py`); and the meeting-offload analysis (summary and follow-up). For a meeting run on another host, `COMMITMENTS_MEETING_MODEL` in the engine `.env` overrides it, and `MEETING_OFFLOAD_MODEL` overrides it for the meeting-offload analysis. |
| 2 | Embedding model | The memory index behind `/recall`, the embeddings helper and the installer. |
| 3 | Translation model | No feature reads it yet. It records the translation model you use. |
| 4 | Speech to text on Lemonade | `scripts/transcribe-media.py` and the meeting-offload worker, when they transcribe through Lemonade. |
| 5 | Text to speech | No feature reads it yet. It records the speech model you use. |
| 6 to 13 | free | Nothing reads them. Fill one when a new feature needs its own model, or use one to note a model you keep for later. |

One model, slot 1, does all of the text work. If the meeting jobs run on a different machine, that machine needs the slot 1 model too, or you set the two `.env` overrides above to a model it has.

Three cautions:

- **Slot 2 needs a rebuild after a change.** The memory index stores what the embedding model produced. After you change slot 2, run `.venv/bin/python scripts/memory-index.py build --force` right away. Until you do, a query is embedded with the new model and compared against vectors made by the old one, and the results are wrong without any error.
- **Slot 4 is for Lemonade names only.** The faster-whisper engine uses its own names, such as `large-v3` and `medium`, and those are not set in this file.
- **Slot 1 and thinking.** The commitments scan asks the model not to think when the slot sets no `thinking`. Write `thinking: false` to make that visible for every feature on slot 1, chronicle and the meeting analysis included, or `thinking: true` to switch it on. With thinking on, or with no switch sent, each request also asks for a low reasoning effort.

## 4. How it is used when a feature runs

Every feature reads the file at the start of every run, through one reader, `scripts/utils/local_models.py`. So an edit takes effect on the next run, and nothing has to be restarted.

The reader never raises, but a feature that needs a model stops without it. When the file is missing, when it is not valid YAML, when the slot a feature needs is missing or its `id` is empty, that feature stops before it calls any model, with exit code 2 and one line naming the slot to fill, for example `commitments: slot 1 of the models file `local-models` is empty; fill it`. The code names no model of its own, not even as a fallback. Health checks report the empty slot instead of stopping, and transcription with no engine chosen and slot 4 empty uses the local engine. A public copy of the engine with no data repository still starts; the features that call a model wait until you fill their slot.

`thinking` accepts only the YAML words `true` and `false`. Anything else is refused with one log line and treated as absent. Words such as `on`, `off`, `yes` and `no` are not used, because different YAML versions read them differently.

## 5. How to create it

On a fresh install the installer creates the file for you and asks for three names: the main LLM (slot 1), the embedding model (slot 2) and the speech to text model (slot 4). Give them on the command line instead with `--llm-model`, `--embed-model` and `--stt-model`, or answer `later` and fill the slot in the file afterwards. See `INSTALL.md`.

To create the file by hand:

1. Print where the file goes:

   ```bash
   .venv/bin/python scripts/data-path.py path local-models
   ```

   On a standard install it prints `<target>/data/system/config/local-models.yaml`.

2. Copy the template there:

   ```bash
   cp scripts/local-models.example.yaml "$(.venv/bin/python scripts/data-path.py path local-models)"
   ```

3. Look up the models your model server offers, and write those names into the `id` of the slots you use. Lemonade Server lists them at `/api/v1/models` on its address; for another server, use its own model list. Fill only the slots you need; a feature whose slot is empty stops with a message until you fill it. Slots 1, 2 and 4 are the ones the shipped features read.

A filled example, with public model names:

```yaml
slots:
  1:
    id: Qwen3-30B-A3B-GGUF
    role: Main LLM
    thinking: false
    note: trial from 2026-12-06, review 2026-12-13
  2:
    id: bge-m3
    role: Embedding model
  3:
    id: ""
    role: ""
  4:
    id: Whisper-Large-v3
    role: Speech to text (Lemonade)
  # slots 5 to 13 stay as in the template, with id: ""
```

Keep the quotes off a model name. Quotes are needed only for an empty value, written `""`.

## 6. How to make the workspace use it

There is nothing to restart and nothing to switch on. Once the file is in place, each feature reads it on its next run. Check what the reader sees:

```bash
.venv/bin/python scripts/utils/local_models.py show
```

It prints all thirteen slots with their `id` and `role`, and `[thinking off]` or `[thinking on]` beside a slot that sets it. To check a file before you put it in place, add `--file <path>`. `.venv/bin/python scripts/models.py show` prints the same slots followed by the remote model roles, so one command shows every model the workspace uses.

The names must be ones your model server lists. The reader cannot know what your server offers, so a misspelt name shows up as an error from the server when the feature runs, not in `show`.

To try another model later: edit one `id`, save, and run `show`. For slot 2, rebuild the memory index as described in section 3.

---

## What this guide does not cover yet

- Installing a model server or downloading models. See `INSTALL.md` for the install, and your model server's own documentation for its model list.
- Remote models such as ChatGPT, Kimi, Gemini and Grok. Each task asks for a named role in a second file, the remote models file (registry name `remote-models`, template `scripts/remote-models.example.yaml`), and the calls go through CLIProxyAPI; see `CLIPROXY.md`.
