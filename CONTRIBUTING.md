# Contributing to Positronic

Thank you for your interest in **Positronic**! We aim to keep this repository welcoming, readable, and easy to audit.

---

## Licensing of Contributions

Positronic is licensed under the **Apache License 2.0**.  
There is **no separate Contributor License Agreement (CLA)**. Per Section 5 of the Apache License 2.0, any contribution intentionally submitted for inclusion in this repository (via pull request, patch, or issue) is submitted under the terms and conditions of the Apache License 2.0, without any additional terms or conditions.

---

## Core Principles

1. **Zero third-party runtime dependencies:** Keep the core runtime (`src/positronic/` and `dream/`) strictly Python 3.11+ standard library.
2. **Auditability over cleverness:** Write clear, well-commented code with explicit error handling and helpful docstrings explaining *why* a mechanism exists.
3. **Security by default:** Follow OWASP secure coding practices:
   - Never use `shell=True`, `eval`, or `exec` on untrusted input.
   - Always use parameterized SQL (`?` placeholders).
   - Validate paths with `os.path.realpath` containment checks.
   - Keep default binds on `127.0.0.1` and optional integrations disabled until configured.
4. **No personal data or secrets:** Never commit personal transcripts, real IPs, credentials, or private hostnames in code, docs, or test fixtures.

---

## Local Development & Testing

```bash
# Syntax check all Python files
python3 -m py_compile src/positronic/*.py dream/*.py tests/*.py examples/minimal-webui/*.py

# Run the unit test suite
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

---

## Pull Request Checklist

- [ ] Code uses Python 3.11+ stdlib only (no new runtime dependencies)
- [ ] Docstrings and inline comments are clear, friendly, and accurate
- [ ] Security boundaries (path containment, SSRF guard, parameterized SQL, no `shell=True`) are preserved
- [ ] `py_compile` and `unittest` pass cleanly
- [ ] Documentation (`README.md` / `docs/`) is updated if behavior or configuration changed
