# Repository Coverage

[Full report](https://htmlpreview.github.io/?https://github.com/andgineer/llmbroker/blob/python-coverage-comment-action-data/htmlcov/index.html)

| Name                                      |    Stmts |     Miss |   Cover |   Missing |
|------------------------------------------ | -------: | -------: | ------: | --------: |
| src/llmbroker/\_\_about\_\_.py            |        1 |        1 |      0% |         1 |
| src/llmbroker/\_\_main\_\_.py             |        4 |        4 |      0% |       3-8 |
| src/llmbroker/aws/secrets.py              |       43 |        2 |     95% |    39, 67 |
| src/llmbroker/backends/driver.py          |        8 |        0 |    100% |           |
| src/llmbroker/backends/inmemory.py        |       42 |        1 |     98% |        20 |
| src/llmbroker/backends/ports.py           |      100 |        0 |    100% |           |
| src/llmbroker/backends/spec.py            |       17 |        0 |    100% |           |
| src/llmbroker/backends/sql.py             |       53 |        0 |    100% |           |
| src/llmbroker/broker/aliases.py           |       94 |        2 |     98% |    49, 67 |
| src/llmbroker/broker/attempt.py           |      146 |        7 |     95% |106-108, 179-180, 239-240 |
| src/llmbroker/broker/broker.py            |      238 |        7 |     97% |72, 259, 305-307, 323, 395 |
| src/llmbroker/broker/catalog.py           |      102 |        0 |    100% |           |
| src/llmbroker/broker/curated.py           |       64 |        0 |    100% |           |
| src/llmbroker/broker/declared.py          |       43 |        3 |     93% |28, 38, 76 |
| src/llmbroker/broker/health.py            |      116 |        1 |     99% |       141 |
| src/llmbroker/broker/keyring.py           |       77 |        2 |     97% |   16, 118 |
| src/llmbroker/broker/learning.py          |       67 |        0 |    100% |           |
| src/llmbroker/broker/llms.py              |      136 |        0 |    100% |           |
| src/llmbroker/broker/merge.py             |       65 |        0 |    100% |           |
| src/llmbroker/broker/model\_list\_file.py |       62 |        0 |    100% |           |
| src/llmbroker/broker/options.py           |       25 |        0 |    100% |           |
| src/llmbroker/broker/pool.py              |      218 |        0 |    100% |           |
| src/llmbroker/broker/pool\_view.py        |       25 |        0 |    100% |           |
| src/llmbroker/broker/presets.py           |      112 |        2 |     98% |   210-211 |
| src/llmbroker/broker/refresher.py         |      171 |        1 |     99% |       118 |
| src/llmbroker/broker/report.py            |       25 |        0 |    100% |           |
| src/llmbroker/broker/result.py            |       99 |        0 |    100% |           |
| src/llmbroker/broker/route\_state.py      |       38 |        0 |    100% |           |
| src/llmbroker/broker/router.py            |      177 |        9 |     95% |227-229, 267-271, 296 |
| src/llmbroker/broker/source.py            |       48 |        2 |     96% |     29-30 |
| src/llmbroker/broker/stamps.py            |       35 |        3 |     91% | 42, 56-57 |
| src/llmbroker/broker/stats.py             |       15 |        0 |    100% |           |
| src/llmbroker/broker/stream\_owner.py     |      413 |        6 |     99% |93, 340, 356, 493, 502, 562 |
| src/llmbroker/broker/streaming.py         |      207 |        2 |     99% |   172-173 |
| src/llmbroker/broker/verdict.py           |       37 |        0 |    100% |           |
| src/llmbroker/chat.py                     |      134 |        5 |     96% |41, 76-77, 257-258 |
| src/llmbroker/cli.py                      |       82 |        3 |     96% |   100-102 |
| src/llmbroker/direct.py                   |      163 |        3 |     98% |150, 235-236 |
| src/llmbroker/exceptions.py               |       51 |        0 |    100% |           |
| src/llmbroker/home.py                     |       60 |        7 |     88% |24-25, 28-29, 31, 41-42 |
| src/llmbroker/http\_status.py             |       15 |        0 |    100% |           |
| src/llmbroker/integrations/alembic.py     |        2 |        0 |    100% |           |
| src/llmbroker/journal\_policy.py          |       18 |        0 |    100% |           |
| src/llmbroker/models.py                   |      233 |        0 |    100% |           |
| src/llmbroker/mongodb/driver.py           |       87 |        4 |     95% |21, 63, 175-176 |
| src/llmbroker/mongodb/registry.py         |        6 |        0 |    100% |           |
| src/llmbroker/mongodb/secrets.py          |        6 |        0 |    100% |           |
| src/llmbroker/mongodb/store.py            |        8 |        0 |    100% |           |
| src/llmbroker/optimizer.py                |       81 |        1 |     99% |       167 |
| src/llmbroker/postgres/driver.py          |      102 |        5 |     95% |86, 101, 103, 165-166 |
| src/llmbroker/postgres/registry.py        |        6 |        0 |    100% |           |
| src/llmbroker/postgres/secrets.py         |        6 |        0 |    100% |           |
| src/llmbroker/postgres/store.py           |        8 |        0 |    100% |           |
| src/llmbroker/protocols/chat.py           |        4 |        0 |    100% |           |
| src/llmbroker/protocols/registry.py       |        8 |        0 |    100% |           |
| src/llmbroker/protocols/secrets.py        |        7 |        0 |    100% |           |
| src/llmbroker/protocols/store.py          |        8 |        0 |    100% |           |
| src/llmbroker/sqlite/driver.py            |      144 |        2 |     99% |   236-237 |
| src/llmbroker/sqlite/registry.py          |        6 |        0 |    100% |           |
| src/llmbroker/sqlite/secrets.py           |        6 |        0 |    100% |           |
| src/llmbroker/sqlite/store.py             |        8 |        0 |    100% |           |
| src/llmbroker/standalone/registry.py      |       80 |        0 |    100% |           |
| src/llmbroker/standalone/secrets.py       |       85 |        4 |     95% |29, 127, 134, 139 |
| src/llmbroker/standalone/store.py         |      149 |        5 |     97% |157, 180-181, 213-214 |
| src/llmbroker/sync.py                     |      317 |        7 |     98% |185-186, 263, 317, 328-330 |
| src/llmbroker/tool\_loop.py               |       48 |        1 |     98% |        33 |
| src/llmbroker/util/atomic.py              |       17 |        3 |     82% |     29-31 |
| src/llmbroker/vault/secrets.py            |       29 |        3 |     90% | 26, 62-63 |
| src/llmbroker/wire/chat\_completions.py   |       56 |        0 |    100% |           |
| src/llmbroker/wire/protocol.py            |       11 |        0 |    100% |           |
| src/llmbroker/wire/responses.py           |      143 |        3 |     98% |43, 53, 104 |
| src/llmbroker/wire/usage.py               |       40 |        0 |    100% |           |
| **TOTAL**                                 | **5357** |  **111** | **98%** |           |


## Setup coverage badge

Below are examples of the badges you can use in your main branch `README` file.

### Direct image

[![Coverage badge](https://raw.githubusercontent.com/andgineer/llmbroker/python-coverage-comment-action-data/badge.svg)](https://htmlpreview.github.io/?https://github.com/andgineer/llmbroker/blob/python-coverage-comment-action-data/htmlcov/index.html)

This is the one to use if your repository is private or if you don't want to customize anything.

### [Shields.io](https://shields.io) Json Endpoint

[![Coverage badge](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/andgineer/llmbroker/python-coverage-comment-action-data/endpoint.json)](https://htmlpreview.github.io/?https://github.com/andgineer/llmbroker/blob/python-coverage-comment-action-data/htmlcov/index.html)

Using this one will allow you to [customize](https://shields.io/endpoint) the look of your badge.
It won't work with private repositories. It won't be refreshed more than once per five minutes.

### [Shields.io](https://shields.io) Dynamic Badge

[![Coverage badge](https://img.shields.io/badge/dynamic/json?color=brightgreen&label=coverage&query=%24.message&url=https%3A%2F%2Fraw.githubusercontent.com%2Fandgineer%2Fllmbroker%2Fpython-coverage-comment-action-data%2Fendpoint.json)](https://htmlpreview.github.io/?https://github.com/andgineer/llmbroker/blob/python-coverage-comment-action-data/htmlcov/index.html)

This one will always be the same color. It won't work for private repos. I'm not even sure why we included it.

## What is that?

This branch is part of the
[python-coverage-comment-action](https://github.com/marketplace/actions/python-coverage-comment)
GitHub Action. All the files in this branch are automatically generated and may be
overwritten at any moment.