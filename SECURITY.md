# Security Policy

## Sensitive information

Never commit any of the following:

- ASMR.one usernames, passwords, access tokens, cookies, or token-cache files
- Marked playlist IDs or private account metadata
- aria2 RPC secrets or configuration files containing them
- Local absolute paths that identify a person or machine
- State manifests, logs, downloaded audio, covers, or personal backups

Keep real values in the local, gitignored `config.py` and the external CLI configuration directories.

## Reporting

For a suspected credential exposure, revoke or rotate the affected credential first. Then report the affected commit/path to the repository maintainer privately. Removing a secret in a later commit does not remove it from Git history.
