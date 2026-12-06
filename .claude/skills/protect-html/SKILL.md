---
name: protect-html
description: >
  Make a password-protected copy of an HTML file the operator names, with StatiCrypt 3.5.4: the page is
  encrypted (AES-256, password from STATICRYPT_PASSWORD in the engine .env) and opens only after
  the password is typed in the browser. Writes <name>-protected.html beside the original. Use when
  the user says "protect this HTML", "password-protect this page", "encrypt this HTML file"
  or names an HTML file that must be protected
  with cryptography. Do NOT use for a PDF or DOCX (StatiCrypt encrypts HTML only and would copy
  them unencrypted), for sending or publishing the protected page (a separate step that waits for
  the operator every time), or for gpg or backup encryption.
argument-hint: "<html file>"
allowed-tools: "Read, Bash(.venv/bin/python:*)"
metadata:
  author: Misha Hanin
  email: misha.hanin@headingos.com
  version: "1.0"
x-heading-capability:
  what: >
    A StatiCrypt-protected copy of one HTML file from the data repository, checked before it is
    placed: no text of the original left in it, and the password decrypts it back byte for byte.
  how: >
    Run /protect-html <file>. It runs scripts/html-protect.py protect <file> and reports the Linux
    and Windows paths of <name>-protected.html, written beside the original.
  when: >
    Use when the operator names an HTML file and says it must be protected. Not for PDF or DOCX, not for
    sending or publishing the result, not for gpg or backup encryption.
x-heading-routing:
  category: Operations
  triggers:
    - protect this HTML
    - password-protect this page
    - encrypt this HTML file
  exclusions:
    - "PDF or DOCX -> not supported, StatiCrypt encrypts HTML only"
    - "publish or send the page -> separate step, waits for the operator"
    - "gpg or backup encryption -> not this skill"
  router: auto
---
# Protect HTML (StatiCrypt)

One HTML file in, one password-protected copy out. When the operator names a file, the operator decides that Mirim may encrypt it; never encrypt a file the operator did not name.

## Phase 0: the file

Take the path from the message. With no file named, ask for it once; never guess one. Resolve a registry name with `python scripts/data-path.py path <name>` first; never type a data path by hand.

HTML only. StatiCrypt 3.5.4 encrypts only names that end in `.html` or `.htm` (lowercase). It copies every other file unchanged, so a PDF or DOCX would come out unencrypted. The command refuses them; say so plainly and stop. This skill cannot protect a PDF.

## Phase 1: protect

    .venv/bin/python scripts/html-protect.py protect <file>

Add `--force` only when the operator asks to replace an existing protected copy.

Exit codes:

- 0: done.
- 1: a check failed.
- 2: refused. The file is not HTML, not UTF-8, outside the data repository or missing. Or the password is missing or under 16 characters. Or the copy already exists.
- 3: StatiCrypt is not installed. Run `npm ci --ignore-scripts` in the engine checkout.
- 4: StatiCrypt timed out.

On any non-zero exit the command places nothing beside the original. Report the message as printed.

When the password is missing, tell the operator to set `STATICRYPT_PASSWORD` (16 characters or more) in the engine `.env` themselves. Never ask the operator to type it in chat, never pass it on a command line, never print it.

## Phase 2: report

Report the two lines the command prints: the Linux path and the Windows path of `<name>-protected.html`. Say that the command checked the copy: no text of the original is in it, and the password decrypts it back exactly.

The copy opens on a password screen titled "Restricted Access". It says "This page is encrypted. Enter the access key you were given." with the small line "Encrypted by HEADING OS." under it. It has an "Access key" field and an "UNLOCK" button, in HEADING OS rust `#B4410F` on `#FAFAF7`. A wrong key shows "Access denied. Check the key and try again."

To open it, the browser decrypts the copy with WebCrypto. MEASURED 2026-12-05 in headless Brave: opened from disk through `file://` it decrypts with the right password and stays locked with a wrong one. Other browsers opening it from disk were not checked; served pages need HTTPS or localhost.

To send or publish the protected page is a separate step that waits for the operator every time.

## NEVER

- Never encrypt a PDF, DOCX or any non-HTML file, or a file the operator did not name.
- Never put the password in a command line, a message, a log or a file other than `.env`.
- Never send, upload or publish the protected page as part of this skill.
