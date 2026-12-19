# Issue Tracker

Save one source in the module tab, then choose **Pull issues**. There is no polling. Review each issue's proposed task, branch and prompt. **Copy for Commander** only writes to the clipboard; paste after review. The module never creates a worktree, changes a repository or writes to a tracker.

## Templates

| Provider | Target | Read operation and authentication |
| --- | --- | --- |
| `github_gh` | `repo`: `owner/repo` | Local [GitHub CLI](https://cli.github.com/manual/gh_issue_list), already installed and signed in on the Hub. No module API key. |
| `linear` | `project`: exact project name | At `https://api.linear.app`, a fixed [GraphQL query](https://linear.app/developers/graphql) at `/graphql` with a personal API key in Authorization. For a custom REST bridge, GET `/issues?project=…&limit=20`; return an array or `{"issues":[…]}` with number or identifier, title, optional state, labels and URL. |
| `jira` | `project`: project key | [Jira REST](https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-issue-search/) GET `/rest/api/3/search/jql` with fixed fields. Use a bearer-compatible endpoint and access token, not an email/password pair. |
| `gitlab` | `project`: numeric ID or group/project path | [GitLab REST](https://docs.gitlab.com/api/issues/) GET `/api/v4/projects/{encoded-project}/issues` with optional PRIVATE-TOKEN. |

Use a trusted HTTPS service root, optionally with a deployment prefix, not a full request URL. Do not put credentials, query strings or fragments in that URL. Direct HTTPS checks every DNS result before connecting to a numeric address, keeps the original Host and TLS name, ignores environment proxies and rejects redirects. Public unicast addresses only by default; `allow_loopback` opts into a **literal** HTTPS loopback IP, not LAN addresses or hostnames resolving to loopback. Use a trusted certificate. Socket timeout 10 seconds; response limit 256 KiB. GitHub uses the CLI's own transport and a 10-second process timeout.

## Authenticated routes under `/api/ext/issue-tracker/`

- `GET config` returns `provider`, `base_url`, `project`, `repo`, `allow_loopback` (default false) and `has_api_key`, never the key.
- `POST config` takes a partial settings object (16 KiB maximum). An omitted or empty `api_key` keeps the existing value, `null` clears it. Changing provider or HTTPS origin (including a non-default port) drops the old key. A different, explicitly supplied replacement is accepted. The file `tracker.json` is private extension data, not an encrypted vault; protect the Hub directory. Use read-only credentials.
- `POST pull` with `{}` reads the saved source and returns at most 20 `issues` with normalized fields, `task_id`, `branch` and `prompt`. Only settings persist. Titles, labels and links are untrusted data.

See [Agent setup](AGENT_SETUP.md).
