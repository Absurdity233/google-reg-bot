# Security policy

## Reporting

Open a private security advisory on this repository, or email the maintainers
listed in `pyproject.toml`, for anything that could put a user's credentials or
account data at risk.

## Credentials

This project holds two kinds of secret, and **neither belongs in git**:

| secret | where it lives | how to supply it |
|---|---|---|
| residential proxy gateway (`user:pass@host:port`) | `config.yaml` → `proxy.gateway` | config file, or `GOOGLE_REG_BOT_PROXY` |
| SMS provider API key | `config.yaml` → `sms.api_key` | config file, or `GOOGLE_REG_BOT_SMS_KEY` |

`config.yaml` is git-ignored. `config.example.yaml` is the committed template and
contains placeholders only. If you fork this project, keep that split.

Environment overrides take precedence over the file and are the recommended way
to run in CI or a container:

```bash
export GOOGLE_REG_BOT_PROXY='http://user:pass@host:port'
export GOOGLE_REG_BOT_SMS_KEY='********'
```

## Generated data

`data/` is git-ignored in full. It can contain registered credentials, SMS
activation ids, proxy session ids and full browser profiles. Treat a `data/`
directory as sensitive: never attach it to an issue, and delete it with
`rm -rf data/` (or `Remove-Item data -Recurse`) before sharing a checkout.
