# Security Policy

Never commit:
- ASMR.one usernames, passwords, tokens, cookies, token caches or private account metadata
- Real Marked playlist IDs
- aria2 RPC secrets or private ASMRManager / asmrone config files
- Personal absolute paths, logs, state manifests or recovery databases
- Downloaded audio, cover caches, temporary media or private backups
- Local `config.py`

Keep account data in the gitignored local `config.py` and external CLI configuration directories. If a credential is exposed in Git history, rotate/revoke it first; deleting it in a later commit does not erase the historical value.

For suspected exposure, privately report the affected path and commit to the maintainer after securing the credential.
