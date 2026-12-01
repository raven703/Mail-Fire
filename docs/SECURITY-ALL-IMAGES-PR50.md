# MICE image scan overview — PR 50

Counts are vulnerability/package records, without suppression. Accepted image rows use their recorded scans, not new builds. Surya is paused and is not functionally accepted. Infrastructure candidates are not deployed.

| Image | Critical | High | Medium | Low | Unknown |
|---|---:|---:|---:|---:|---:|
| Runtime | 0 | 0 | 49 | 5 | 0 |
| Parser | 0 | 0 | 49 | 5 | 0 |
| OCR | 0 | 0 | 50 | 5 | 0 |
| Neural | 0 | 0 | 49 | 5 | 0 |
| Semantic | 0 | 0 | 49 | 5 | 0 |
| Converter | 0 | 0 | 94 | 17 | 0 |
| Training | 0 | 0 | 49 | 5 | 0 |
| Surya 0.24 (paused) | 0 | 0 | 58 | 5 | 0 |
| PostgreSQL/pgvector | 2 | 155 | 218 | 172 | 31 |
| RabbitMQ | 0 | 0 | 58 | 5 | 0 |
| Nginx | 0 | 6 | 7 | 3 | 0 |

## Infrastructure comparison

| Image | Before C/H/M/L/U | Candidate C/H/M/L/U |
|---|---|---|
| pgvector | 4/141/246/204/31 | 2/155/218/172/31 |
| rabbitmq | 0/0/30/5/0 | 0/0/58/5/0 |
| nginx | 5/21/20/51/0 | 0/6/7/3/0 |
