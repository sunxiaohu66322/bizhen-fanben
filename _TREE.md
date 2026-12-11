# 文件全量清单（_TREE.md）

> 本文件由同步引擎自动生成，给外部 AI 一次读全结构。
> 仓库：sunxiaohu66322/bizhen-fanben · 文件数：275 · 总大小：14.1 MB

```text

[.]
  .dockerignore                                                                 140 B
  .env.example                                                                 2874 B
  .gitattributes                                                                 35 B
  .gitignore                                                                    142 B
  AGENTS.md                                                                    4313 B
  Dockerfile                                                                    594 B
  DDSH_Cachelogsauto-orchestrator.heal.json                                  55 B
  DDSH_Cachelogsauto-orchestrator.pid                                         4 B
  DDSH_Cachelogsauto-orchestrator.state.json                                951 B
  LICENSE                                                                      1092 B
  README.md                                                                   22651 B
  _autorun.sh                                                                  1197 B
  _backup.sh                                                                    221 B
  _checkdeps.sh                                                                 674 B
  _conc.sh                                                                      426 B
  _diag.sh                                                                      740 B
  _diag2.sh                                                                     665 B
  _ds.sh                                                                        360 B
  _fixlegacy.py                                                                2202 B
  _fixnote.py                                                                  1761 B
  _lbl.py                                                                       269 B
  _listroutes.sh                                                                201 B
  _patch1.py                                                                   4046 B
  _patch_pages.py                                                              9773 B
  _ports.sh                                                                     477 B
  _pp.sh                                                                        540 B
  _px.sh                                                                        442 B
  _repl_bar.py                                                                 4111 B
  _rn.sh                                                                       1032 B
  _rp2.sh                                                                      1437 B
  _run1.sh                                                                      215 B
  _run_progress.sh                                                             1081 B
  _schema.sh                                                                   1025 B
  _speed.sh                                                                    1024 B
  _start_progress.sh                                                            809 B

[app]
  app/__init__.py                                                                 0 B
  app/api/__init__.py                                                             0 B
  app/api/dependencies.py                                                      2382 B
  app/api/routes/__init__.py                                                      0 B
  app/api/routes/assemble.py                                                   5178 B
  app/api/routes/books.py                                                     15187 B
  app/api/routes/chain_page.py                                                 6313 B
  app/api/routes/direct_query.py                                               2484 B
  app/api/routes/distillation.py                                               4085 B
  app/api/routes/health.py                                                     2246 B
  app/api/routes/intimacy.py                                                   3753 B
  app/api/routes/library.py                                                    9388 B
  app/api/routes/longform.py                                                  19362 B
  app/api/routes/longform_cards.py                                            21441 B
  app/api/routes/longform_chain.py                                             3055 B
  app/api/routes/longform_export.py                                            8130 B
  app/api/routes/longform_outline.py                                          13471 B
  app/api/routes/longform_rewrite.py                                           9435 B
  app/api/routes/multi_search.py                                               4765 B
  app/api/routes/observe.py                                                    8856 B
  app/api/routes/prompts.py                                                     905 B
  app/api/routes/search.py                                                     4119 B
  app/api/routes/system.py                                                    22820 B
  app/api/routes/technique_cards.py                                            1770 B
  app/api/search_stream.py                                                     1370 B
  app/clients/__init__.py                                                         0 B
  app/clients/llm_client.py                                                   20391 B
  app/clients/ollama_client.py                                                 4590 B
  app/clients/rerank_client.py                                                 6743 B
  app/config.py                                                                8391 B
  app/db/__init__.py                                                              0 B
  app/db/distillation_repo.py                                                  6179 B
  app/db/intimacy_repo.py                                                      6410 B
  app/db/longform_repo.py                                                     19437 B
  app/db/migrate.py                                                            1162 B
  app/db/models.py                                                            11770 B
  app/db/postgres.py                                                          46938 B
  app/db/qdrant.py                                                             7989 B
  app/db/technique_repo.py                                                     8482 B
  app/logging_config.py                                                        1686 B
  app/main.py                                                                  5651 B
  app/mcp_guide.py                                                             4038 B
  app/mcp_server.py                                                           12809 B
  app/prompts/annotation/v1.py                                                 2198 B
  app/prompts/assembly/__init__.py                                              269 B
  app/prompts/assembly/v1.py                                                   3432 B
  app/prompts/intimacy/__init__.py                                               78 B
  app/prompts/intimacy/v1.py                                                   6734 B
  app/prompts/longform/__init__.py                                              271 B
  app/prompts/longform/v1.py                                                   9771 B
  app/prompts/longform/v2.py                                                  18744 B
  app/prompts/longform/v3.py                                                  25109 B
  app/prompts/query_parsing/v1.py                                               413 B
  app/prompts/reference_evaluation/v1.py                                       2107 B
  app/prompts/rerank/__init__.py                                                 68 B
  app/prompts/rerank/v1.py                                                      679 B
  app/prompts/scene_quality/__init__.py                                          55 B
  app/prompts/scene_quality/v1.py                                              1806 B
  app/prompts/scene_splitting/v1.py                                            1329 B
  app/prompts/style_signature/__init__.py                                       228 B
  app/prompts/style_signature/v1.py                                            1687 B
  app/prompts/unified/__init__.py                                                 0 B
  app/prompts/unified/library.json                                            32337 B
  app/prompts/unified/v1.py                                                    2144 B
  app/services/__init__.py                                                        0 B
  app/services/annotator.py                                                    6021 B
  app/services/assembler.py                                                    9909 B
  app/services/distiller.py                                                   26482 B
  app/services/embedder.py                                                     3999 B
  app/services/fusion.py                                                       1285 B
  app/services/index_worker.py                                                10864 B
  app/services/indexer.py                                                     28527 B
  app/services/intimacy_research.py                                           13931 B
  app/services/llm_splitter.py                                                12038 B
  app/services/longform/__init__.py                                               0 B
  app/services/longform/character_cards.py                                     6524 B
  app/services/longform/compact.py                                             3503 B
  app/services/longform/export.py                                             21306 B
  app/services/longform/model_log.py                                           4295 B
  app/services/longform/outline_service.py                                    28936 B
  app/services/longform/pipeline.py                                           49656 B
  app/services/longform/pipeline_spec.py                                       5203 B
  app/services/longform/rewrite_service.py                                    26115 B
  app/services/longform/schema.py                                             27147 B
  app/services/longform/splitter.py                                            8427 B
  app/services/longform/tokens.py                                              9187 B
  app/services/longform_chain.py                                              17302 B
  app/services/multi_search.py                                                15569 B
  app/services/pipeline.py                                                    14878 B
  app/services/query_parser.py                                                 9590 B
  app/services/reference_evaluator.py                                          8419 B
  app/services/request_planner.py                                              2655 B
  app/services/retriever.py                                                   10270 B
  app/services/run_log.py                                                      3684 B
  app/services/scene_quality.py                                                9969 B
  app/services/schema.py                                                       2810 B
  app/services/sparse.py                                                       1885 B
  app/services/splitter.py                                                     2544 B
  app/services/style_fingerprint.py                                           10585 B
  app/services/style_signature.py                                              4601 B
  app/services/tagger.py                                                       6420 B
  app/services/writing_reference.py                                            8229 B
  app/utils/__init__.py                                                           0 B
  app/utils/epub.py                                                            6618 B
  app/utils/errors.py                                                           372 B
  app/utils/text.py                                                            6963 B
  app/utils/text_encoding.py                                                   3673 B

[.]
  auto_orchestrator.py                                                        24431 B
  compose.yaml                                                                 2745 B

[dashboard]
  dashboard/aa-lf-smoke.js                                                     9635 B
  dashboard/cards.html                                                         7858 B
  dashboard/chain.html                                                        10050 B
  dashboard/distill.html                                                      17884 B
  dashboard/index.html                                                       110920 B
  dashboard/longform.html                                                     48272 B
  dashboard/progress_service.py                                               10447 B
  dashboard/prompts.html                                                       6641 B

[.]
  deploy.sh                                                                     354 B

[docs]
  docs/README.md                                                               1906 B
  docs/distillation.md                                                         5057 B
  docs/longform-acceptance.md                                                 15280 B
  docs/longform-audit.md                                                       6864 B
  docs/longform-rewrite-gap.md                                                 9099 B
  docs/longform-v2.md                                                          3299 B
  docs/longform-v3.1.md                                                        4587 B
  docs/longform-v3.2-chain.md                                                  4416 B
  docs/longform-v3.md                                                          6937 B
  docs/longform.md                                                             8452 B
  docs/manager-start-and-speed-20261211.md                                     3215 B
  docs/model-load-and-truncation-20261211.md                                   4813 B
  docs/prd/archive/novel-rag-prd-v0.8-2026-09-24.md                           88791 B
  docs/prd/novel-rag-prd-v0.9.md                                              40336 B
  docs/prd/v3-adult-intimacy-engine.md                                         8523 B

[.]
  heal_failed.py                                                               6064 B
  keep_progress.sh                                                             1242 B

[migrations]
  migrations/001_init.sql                                                      6320 B
  migrations/002_tag_vocab_aliases.sql                                         1151 B
  migrations/003_reference_evaluation.sql                                      2580 B
  migrations/004_query_parsing_cache.sql                                        302 B
  migrations/005_scene_split_cache.sql                                          262 B
  migrations/006_scene_quality_screen.sql                                      1307 B
  migrations/007_index_job_queue.sql                                           1131 B
  migrations/008_book_distillation.sql                                         1104 B
  migrations/009_technique_cards.sql                                           1938 B
  migrations/010_intimacy_research.sql                                         4745 B
  migrations/011_auto_pipeline.sql                                              429 B
  migrations/012_run_logs.sql                                                   750 B
  migrations/013_longform_analysis.sql                                         4394 B

[.]
  progress_proxy.py                                                            3398 B
  progress_service.py                                                         10447 B
  pyproject.toml                                                               1145 B

[reports]
  reports/archive/retrieval-baseline-ma-zhitu-2026-09-29.md                    2007 B
  reports/longform-tier-20261205.md                                             492 B
  reports/meta-route-diagnosis-2026-11-13.md                                   8505 B
  reports/meta-vector-rebuild-2026-11-16.md                                    2976 B
  reports/retrieval-baseline-multi-book-2026-11-13.md                         11238 B

[scripts]
  scripts/export_public_fixture.py                                             8696 B
  scripts/longform_probe.py                                                   10929 B
  scripts/rebuild_meta_vectors.py                                              7699 B
  scripts/restore_public_postgres.py                                           2235 B
  scripts/restore_public_qdrant.py                                             2709 B
  scripts/seed_technique_cards.py                                             21415 B

[skills]
  skills/novel-rag-writing/SKILL.md                                            4546 B

[sql]
  sql/01_books.sql                                                             1287 B
  sql/02_chapters.sql                                                           578 B
  sql/03_scenes.sql                                                            3407 B
  sql/04_tag_vocab.sql                                                         1041 B
  sql/05_token_map.sql                                                          316 B
  sql/06_annotation_cache.sql                                                   473 B
  sql/07_embedding_cache.sql                                                    384 B
  sql/08_index_jobs.sql                                                        1353 B
  sql/09_reference_evaluation_cache.sql                                         469 B
  sql/10_scene_split_cache.sql                                                  262 B
  sql/11_scene_quality_screen.sql                                              1282 B
  sql/12_index_job_queue.sql                                                   1348 B
  sql/fixtures/public-books/NOTICE.md                                          1002 B
  sql/fixtures/public-books/manifest.json                                      1398 B
  sql/fixtures/public-books/postgres.sql                                    5836844 B
  sql/fixtures/public-books/qdrant/scenes_book_10_v3.jsonl                   343987 B
  sql/fixtures/public-books/qdrant/scenes_book_43_v2.jsonl                  2375224 B
  sql/fixtures/public-books/qdrant/scenes_book_44_v2.jsonl                  3922918 B

[tests]
  tests/__init__.py                                                               0 B
  tests/conftest.py                                                             210 B
  tests/fixtures/build_synthetic_epub.py                                       1085 B
  tests/fixtures/build_synthetic_micro_novel.py                                2337 B
  tests/fixtures/build_truncated_book.py                                       2334 B
  tests/integration/__init__.py                                                   0 B
  tests/integration/support.py                                                  553 B
  tests/integration/test_epub_conversion.py                                    2679 B
  tests/integration/test_index_job_queue.py                                    5245 B
  tests/integration/test_indexer_micro_novel.py                               13197 B
  tests/integration/test_mcp_stdio.py                                          2717 B
  tests/integration/test_postgres_repository.py                               11290 B
  tests/integration/test_qdrant_adapter.py                                     1825 B
  tests/integration/test_query_cache.py                                        1384 B
  tests/real/run_ma_zhitu.py                                                   4079 B
  tests/real/run_meta_route_diagnosis.py                                      16417 B
  tests/real/run_retrieval_baseline.py                                        21256 B
  tests/unit/__init__.py                                                          0 B
  tests/unit/api/test_assemble_api.py                                          3152 B
  tests/unit/api/test_book_upload_api.py                                       7957 B
  tests/unit/api/test_books_api.py                                             9294 B
  tests/unit/api/test_database_schema_error.py                                  816 B
  tests/unit/api/test_direct_query_api.py                                      3228 B
  tests/unit/api/test_health_api.py                                            1647 B
  tests/unit/api/test_multi_search_api.py                                      7263 B
  tests/unit/api/test_observe_api.py                                           3940 B
  tests/unit/api/test_search_api.py                                            3180 B
  tests/unit/clients/test_llm_client.py                                        4975 B
  tests/unit/clients/test_ollama_client.py                                     2950 B
  tests/unit/clients/test_rerank_client.py                                     7277 B
  tests/unit/db/test_postgres_helpers.py                                       1138 B
  tests/unit/db/test_qdrant_adapter.py                                         1922 B
  tests/unit/fixtures/test_truncated_book.py                                   2064 B
  tests/unit/services/test_annotator.py                                        3744 B
  tests/unit/services/test_assembler.py                                        4276 B
  tests/unit/services/test_embedder.py                                         2925 B
  tests/unit/services/test_fusion.py                                            791 B
  tests/unit/services/test_index_worker.py                                     5638 B
  tests/unit/services/test_indexer.py                                          7333 B
  tests/unit/services/test_llm_splitter.py                                     8190 B
  tests/unit/services/test_multi_search.py                                     7312 B
  tests/unit/services/test_query_parser.py                                     4199 B
  tests/unit/services/test_reference_evaluator.py                              6356 B
  tests/unit/services/test_request_planner.py                                  1118 B
  tests/unit/services/test_retriever.py                                        3942 B
  tests/unit/services/test_scene_quality.py                                    6402 B
  tests/unit/services/test_sparse.py                                            822 B
  tests/unit/services/test_splitter.py                                          938 B
  tests/unit/services/test_style_signature.py                                  1902 B
  tests/unit/services/test_tagger.py                                           1492 B
  tests/unit/services/test_writing_reference.py                                4216 B
  tests/unit/test_mcp_server.py                                                1993 B
  tests/unit/test_public_fixture.py                                            1267 B
  tests/unit/test_rerank_config.py                                             1497 B
  tests/unit/utils/test_epub.py                                                1744 B
  tests/unit/utils/test_text.py                                                2500 B
  tests/马之途.txt                                                               34675 B

[.]
  uv.lock                                                                    434845 B
  操作面板.md                                                                      3327 B
```
