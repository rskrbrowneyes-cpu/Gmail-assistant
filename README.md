# Assistant IA Gmail (Mistral Workflows)

Worker Mistral Workflows qui résume la boîte de réception Gmail **à la demande**
(pas de cron). Le résumé est renvoyé dans le résultat du workflow (aucun email
n'est envoyé) : chaque email est résumé dans sa langue d'origine, la synthèse
globale est en français.

## Workflow

`gmail_inbox_digest` — paramètres (`DigestInput`) :

| Paramètre        | Défaut                  | Bornes        |
|------------------|-------------------------|---------------|
| `query`          | `in:inbox is:unread`    | —             |
| `max_threads`    | 15                      | 1 à 50        |
| `max_body_chars` | 3000                    | 200 à 20000   |

Sortie (`DigestOutput`) : `matched_threads`, `summarized_threads`, `digest_fr`
(synthèse globale en français) et `emails` (un résumé par conversation :
expéditeur, sujet, langue, résumé, `needs_reply`).

Le workflow utilise le connecteur Gmail (`on_behalf_of=True`) : l'exécution est
lancée en tant qu'utilisateur, les identifiants Gmail OAuth sont résolus à la
volée. Réseau uniquement dans les activités (`search_threads`, `get_thread`,
résumé LLM `mistral-medium-latest`).

## Développement

```bash
uv sync
uv run pytest
```

Configuration : copier `.env.example` vers `.env`.

## Déploiement

Déploiement managé avec `hardened=true` (requis par `on_behalf_of`) :

```bash
deploy_workflow_deployment \
  --deployment_name gmail-assistant-worker \
  --github_url https://github.com/rskrbrowneyes-cpu/Gmail-assistant \
  --revision <sha> --build_directory . --dockerfile_path Dockerfile \
  --hardened true
```

Exécution à la demande :

```bash
execute_workflow --deployment_name gmail-assistant-worker \
  --workflow_name gmail_inbox_digest \
  --input '{"query": "in:inbox is:unread", "max_threads": 5}'
```
