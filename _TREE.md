# 文件全量清单（_TREE.md）

> 本文件由同步引擎自动生成，给外部 AI 一次读全结构。
> 仓库：sunxiaohu66322/bizhen-fanben · 文件数：309 · 总大小：15.5 MB

```text

[.]
  .dockerignore                                                                 127 B
  .env.example                                                                 2767 B
  .gitattributes                                                                 35 B
  .gitignore                                                                    142 B
  AGENTS.md                                                                    9534 B
  Dockerfile                                                                    594 B
  LICENSE                                                                      1071 B
  README.md                                                                   25966 B

[app]
  app/__init__.py                                                                 0 B
  app/api/__init__.py                                                             0 B
  app/api/dependencies.py                                                      2304 B
  app/api/routes/__init__.py                                                      0 B
  app/api/routes/activities.py                                                 7075 B
  app/api/routes/adaptive.py                                                  65706 B
  app/api/routes/assemble.py                                                   5044 B
  app/api/routes/books.py                                                     14586 B
  app/api/routes/chain_page.py                                                 9972 B
  app/api/routes/control.py                                                   17774 B
  app/api/routes/direct_query.py                                               2398 B
  app/api/routes/health.py                                                     2163 B
  app/api/routes/library.py                                                   12789 B
  app/api/routes/live.py                                                       9349 B
  app/api/routes/longform.py                                                  19932 B
  app/api/routes/longform_cards.py                                            21397 B
  app/api/routes/longform_chain.py                                             3545 B
  app/api/routes/longform_export.py                                           20847 B
  app/api/routes/longform_outline.py                                          13471 B
  app/api/routes/longform_rewrite.py                                           9435 B
  app/api/routes/longform_seed.py                                              5893 B
  app/api/routes/multi_search.py                                               4652 B
  app/api/routes/observe.py                                                    8637 B
  app/api/routes/oneclick.py                                                  95584 B
  app/api/routes/prompts.py                                                     905 B
  app/api/routes/provider.py                                                  16223 B
  app/api/routes/search.py                                                     4020 B
  app/api/routes/system.py                                                    17549 B
  app/api/search_stream.py                                                     1330 B
  app/cli/__init__.py                                                           114 B
  app/cli/http_cli.py                                                         36307 B
  app/cli/novelctl.py                                                         52081 B
  app/clients/__init__.py                                                         0 B
  app/clients/llm_client.py                                                   32000 B
  app/clients/ollama_client.py                                                 4474 B
  app/clients/rerank_client.py                                                 6596 B
  app/clients/uncensor.py                                                      2903 B
  app/config.py                                                               14188 B
  app/db/__init__.py                                                              0 B
  app/db/longform_repo.py                                                     19437 B
  app/db/migrate.py                                                            1123 B
  app/db/models.py                                                            11487 B
  app/db/postgres.py                                                          46938 B
  app/db/qdrant.py                                                             7762 B
  app/logging_config.py                                                        1623 B
  app/main.py                                                                  8791 B
  app/mcp_guide.py                                                             3953 B
  app/mcp_server.py                                                           26871 B
  app/models/ocr_v6/ppocrv6_dict.txt                                          74947 B
  app/prompts/adaptive/__init__.py                                              152 B
  app/prompts/adaptive/library.py                                              4195 B
  app/prompts/adaptive/v1.py                                                  38275 B
  app/prompts/annotation/v1.py                                                 2139 B
  app/prompts/assembly/__init__.py                                              261 B
  app/prompts/assembly/v1.py                                                   3329 B
  app/prompts/longform/__init__.py                                              271 B
  app/prompts/longform/v1.py                                                   9771 B
  app/prompts/longform/v2.py                                                  18744 B
  app/prompts/longform/v3.py                                                  25369 B
  app/prompts/query_parsing/v1.py                                               407 B
  app/prompts/reference_evaluation/v1.py                                       2048 B
  app/prompts/rerank/__init__.py                                                 67 B
  app/prompts/rerank/v1.py                                                      661 B
  app/prompts/scene_quality/__init__.py                                          54 B
  app/prompts/scene_quality/v1.py                                              1775 B
  app/prompts/scene_splitting/v1.py                                            1304 B
  app/prompts/style_signature/__init__.py                                       221 B
  app/prompts/style_signature/v1.py                                            1642 B
  app/prompts/unified/__init__.py                                                 0 B
  app/prompts/unified/library.json                                            32337 B
  app/prompts/unified/v1.py                                                    2144 B
  app/services/__init__.py                                                        0 B
  app/services/adaptive/__init__.py                                              84 B
  app/services/adaptive/adult_scene.py                                        61356 B
  app/services/adaptive/age_anchor.py                                         47794 B
  app/services/adaptive/age_anchor_stage.py                                   11997 B
  app/services/adaptive/characters.py                                         15554 B
  app/services/adaptive/consistency.py                                        18706 B
  app/services/adaptive/content_index.py                                      11965 B
  app/services/adaptive/craft_scene.py                                        23430 B
  app/services/adaptive/export_pkg.py                                         98370 B
  app/services/adaptive/foreshadow.py                                          4834 B
  app/services/adaptive/legacy_reuse.py                                       51898 B
  app/services/adaptive/llm.py                                                22508 B
  app/services/adaptive/locator.py                                            33123 B
  app/services/adaptive/modes.py                                              11697 B
  app/services/adaptive/outline_range.py                                      18416 B
  app/services/adaptive/plot.py                                               45571 B
  app/services/adaptive/pre_clean.py                                          15611 B
  app/services/adaptive/preprocess.py                                          8585 B
  app/services/adaptive/repair.py                                             49211 B
  app/services/adaptive/runner.py                                             84186 B
  app/services/adaptive/sampling.py                                           12346 B
  app/services/adaptive/schema.py                                              2342 B
  app/services/adaptive/source_clean.py                                       11047 B
  app/services/adaptive/store.py                                              70419 B
  app/services/adaptive/style.py                                              38182 B
  app/services/adaptive/tags.py                                                6331 B
  app/services/annotator.py                                                    5869 B
  app/services/assembler.py                                                    9638 B
  app/services/embedder.py                                                     3888 B
  app/services/fusion.py                                                       1251 B
  app/services/index_worker.py                                                 9693 B
  app/services/indexer.py                                                     22590 B
  app/services/llm_splitter.py                                                10402 B
  app/services/longform/__init__.py                                               0 B
  app/services/longform/chapter_prep.py                                        2152 B
  app/services/longform/character_cards.py                                     6524 B
  app/services/longform/compact.py                                             3503 B
  app/services/longform/export.py                                             26561 B
  app/services/longform/model_log.py                                           4295 B
  app/services/longform/outline_service.py                                    30571 B
  app/services/longform/pipeline.py                                           56602 B
  app/services/longform/pipeline_spec.py                                       7842 B
  app/services/longform/quality.py                                            10672 B
  app/services/longform/rewrite_service.py                                    26115 B
  app/services/longform/schema.py                                             27256 B
  app/services/longform/seed.py                                               15186 B
  app/services/longform/splitter.py                                            8427 B
  app/services/longform/tokens.py                                              9187 B
  app/services/longform_chain.py                                              27214 B
  app/services/model_swap.py                                                   8920 B
  app/services/multi_search.py                                                15225 B
  app/services/query_parser.py                                                11892 B
  app/services/reference_evaluator.py                                          8211 B
  app/services/request_planner.py                                              2579 B
  app/services/retriever.py                                                   10036 B
  app/services/run_log.py                                                      5142 B
  app/services/scene_quality.py                                                9743 B
  app/services/schema.py                                                       2707 B
  app/services/sparse.py                                                       1806 B
  app/services/splitter.py                                                     2464 B
  app/services/style_signature.py                                              4478 B
  app/services/tagger.py                                                       3751 B
  app/services/writing_reference.py                                            8024 B
  app/utils/__init__.py                                                           0 B
  app/utils/epub.py                                                            6437 B
  app/utils/errors.py                                                           350 B
  app/utils/ocr.py                                                             4392 B
  app/utils/ocr_v6.py                                                         17729 B
  app/utils/pdf_text.py                                                        2607 B
  app/utils/text.py                                                            7703 B
  app/utils/text_encoding.py                                                   4008 B

[.]
  compose.yaml                                                                 3115 B

[dashboard]
  dashboard/adaptive.html                                                     30436 B
  dashboard/chain.html                                                        14863 B
  dashboard/index.html                                                       103936 B
  dashboard/library.html                                                      11792 B
  dashboard/longform.html                                                     48288 B
  dashboard/prompts.html                                                       6641 B

[docs]
  docs/ACCEPTANCE_MATRIX.md                                                   15858 B
  docs/ADAPTIVE_READING_SPEC.md                                               25290 B
  docs/CLI-MCP-活跃任务与全局观察-20261218.md                                           3931 B
  docs/DATA_REVISION_POLICY.md                                                 4637 B
  docs/DEPLOYMENT_STATUS.md                                                   10353 B
  docs/DUAL_LANE_DISPATCH_20261218.md                                         10653 B
  docs/EXECUTION_BLOCKERS.md                                                   6764 B
  docs/FINAL_HANDOFF_REPORT_20261216.md                                        8375 B
  docs/LOCAL_MODEL_OFFLOAD_PLAN_20261218.md                                    7723 B
  docs/MAINTENANCE_COMMANDS.md                                                 7640 B
  docs/ONE_CLICK_UI_20261216.md                                                3281 B
  docs/PERFORMANCE_OPTIMIZATION_PLAN_20261216.md                               5881 B
  docs/PROVIDER_TWO_SCHEMES.md                                                 3646 B
  docs/README.md                                                               3521 B
  docs/REMAINING_TASKS.md                                                      8492 B
  docs/REPAIR_API_CONTRACT.md                                                  8420 B
  docs/RUNTIME_VERIFICATION.md                                                12753 B
  docs/SOURCE_CLEAN_TRUST_20261221.md                                          3971 B
  docs/TARGETED_REPAIR_SPEC.md                                                 8148 B
  docs/TWO_CATEGORY_ANALYSIS_AND_GLOBAL_ANALYZE_20261217.md                    6883 B
  docs/maintenance-capabilities.json                                          15124 B
  docs/prd/archive/novel-rag-prd-v0.8-2026-09-24.md                           87086 B
  docs/prd/novel-rag-prd-v0.9.md                                              39677 B
  docs/tasks/NOVEL-RAG-ADAPTIVE-READING-V3.md                                 10094 B

[migrations]
  migrations/001_init.sql                                                      6162 B
  migrations/002_tag_vocab_aliases.sql                                         1104 B
  migrations/003_reference_evaluation.sql                                      2514 B
  migrations/004_query_parsing_cache.sql                                        293 B
  migrations/005_scene_split_cache.sql                                          254 B
  migrations/006_scene_quality_screen.sql                                      1272 B
  migrations/007_index_job_queue.sql                                           1109 B
  migrations/012_run_logs.sql                                                   750 B
  migrations/013_longform_analysis.sql                                         4394 B
  migrations/014_adaptive_reading.sql                                         15906 B
  migrations/015_adaptive_legacy_import.sql                                     746 B
  migrations/016_book_tags.sql                                                  429 B

[.]
  pyproject.toml                                                               1332 B

[reports]
  reports/archive/retrieval-baseline-ma-zhitu-2026-09-29.md                    2007 B
  reports/longform-tier-20261205.md                                             492 B
  reports/meta-route-diagnosis-2026-11-13.md                                   8505 B
  reports/meta-vector-rebuild-2026-11-16.md                                    2976 B
  reports/retrieval-baseline-multi-book-2026-11-13.md                         11238 B

[runtime]
  runtime/provider.json                                                         160 B
  runtime/uncensor.md                                                           816 B

[scripts]
  scripts/export_public_fixture.py                                             8488 B
  scripts/rebuild_meta_vectors.py                                              7513 B
  scripts/restore_public_postgres.py                                           2177 B
  scripts/restore_public_qdrant.py                                             2640 B

[skills]
  skills/novel-rag-writing/SKILL.md                                            4445 B

[sql]
  sql/01_books.sql                                                             1260 B
  sql/02_chapters.sql                                                           564 B
  sql/03_scenes.sql                                                            3342 B
  sql/04_tag_vocab.sql                                                         1021 B
  sql/05_token_map.sql                                                          307 B
  sql/06_annotation_cache.sql                                                   462 B
  sql/07_embedding_cache.sql                                                    374 B
  sql/08_index_jobs.sql                                                        1325 B
  sql/09_reference_evaluation_cache.sql                                         458 B
  sql/10_scene_split_cache.sql                                                  254 B
  sql/11_scene_quality_screen.sql                                              1251 B
  sql/12_index_job_queue.sql                                                   1320 B
  sql/13_book_tags.sql                                                          459 B
  sql/fixtures/public-books/NOTICE.md                                           993 B
  sql/fixtures/public-books/manifest.json                                      1398 B
  sql/fixtures/public-books/postgres.sql                                    5836844 B
  sql/fixtures/public-books/qdrant/scenes_book_10_v3.jsonl                   343987 B
  sql/fixtures/public-books/qdrant/scenes_book_43_v2.jsonl                  2375224 B
  sql/fixtures/public-books/qdrant/scenes_book_44_v2.jsonl                  3922918 B

[tests]
  tests/__init__.py                                                               0 B
  tests/adaptive_test_support.py                                              13707 B
  tests/conftest.py                                                             205 B
  tests/fake_adaptive_store.py                                                41950 B
  tests/fixtures/build_synthetic_epub.py                                       1049 B
  tests/fixtures/build_synthetic_micro_novel.py                                2275 B
  tests/fixtures/build_synthetic_pdf.py                                        1686 B
  tests/fixtures/build_truncated_book.py                                       2253 B
  tests/integration/__init__.py                                                   0 B
  tests/integration/support.py                                                  534 B
  tests/integration/test_epub_conversion.py                                    2605 B
  tests/integration/test_index_job_queue.py                                    5115 B
  tests/integration/test_indexer_micro_novel.py                               12861 B
  tests/integration/test_mcp_stdio.py                                          2643 B
  tests/integration/test_postgres_repository.py                               10971 B
  tests/integration/test_qdrant_adapter.py                                     1770 B
  tests/integration/test_query_cache.py                                        1348 B
  tests/real/run_ma_zhitu.py                                                   3977 B
  tests/real/run_meta_route_diagnosis.py                                      16051 B
  tests/real/run_retrieval_baseline.py                                        20797 B
  tests/test_adaptive_reading.py                                              26692 B
  tests/test_adult_retry_missing.py                                            4489 B
  tests/test_adult_scene.py                                                   10611 B
  tests/test_age_anchor_stage.py                                               5831 B
  tests/test_chapter_gap_guard.py                                              2606 B
  tests/test_chapter_resume.py                                                 5041 B
  tests/test_craft_scene.py                                                    4742 B
  tests/test_dependency_repair.py                                             14663 B
  tests/test_dual_lane.py                                                      9877 B
  tests/test_general_acceptance.py                                             8314 B
  tests/test_incremental_export.py                                            17020 B
  tests/test_legacy_reuse.py                                                  40685 B
  tests/test_progress_and_usage.py                                             4718 B
  tests/test_runner_pipeline.py                                                9353 B
  tests/test_seed_quality_v41.py                                               7451 B
  tests/test_source_clean.py                                                   2482 B
  tests/test_source_locator.py                                                13680 B
  tests/test_supplement_steps.py                                               5490 B
  tests/test_targeted_review.py                                               17571 B
  tests/test_v42_fixes.py                                                      6078 B
  tests/unit/__init__.py                                                          0 B
  tests/unit/api/test_assemble_api.py                                          3062 B
  tests/unit/api/test_book_upload_api.py                                       9551 B
  tests/unit/api/test_books_api.py                                            10631 B
  tests/unit/api/test_database_schema_error.py                                  790 B
  tests/unit/api/test_direct_query_api.py                                      3121 B
  tests/unit/api/test_health_api.py                                            1587 B
  tests/unit/api/test_multi_search_api.py                                      7086 B
  tests/unit/api/test_observe_api.py                                           3849 B
  tests/unit/api/test_search_api.py                                            3095 B
  tests/unit/clients/test_anthropic_client.py                                  5729 B
  tests/unit/clients/test_llm_client.py                                        4813 B
  tests/unit/clients/test_ollama_client.py                                     2854 B
  tests/unit/clients/test_rerank_client.py                                     7086 B
  tests/unit/db/test_postgres_helpers.py                                       1100 B
  tests/unit/db/test_qdrant_adapter.py                                         1863 B
  tests/unit/fixtures/test_truncated_book.py                                   2005 B
  tests/unit/services/test_annotator.py                                        3635 B
  tests/unit/services/test_assembler.py                                        4169 B
  tests/unit/services/test_embedder.py                                         2836 B
  tests/unit/services/test_fusion.py                                            771 B
  tests/unit/services/test_index_worker.py                                     5463 B
  tests/unit/services/test_indexer.py                                          7110 B
  tests/unit/services/test_llm_splitter.py                                     7956 B
  tests/unit/services/test_multi_search.py                                     7118 B
  tests/unit/services/test_query_parser.py                                     4074 B
  tests/unit/services/test_reference_evaluator.py                              6174 B
  tests/unit/services/test_request_planner.py                                  1084 B
  tests/unit/services/test_retriever.py                                        3833 B
  tests/unit/services/test_scene_quality.py                                    6240 B
  tests/unit/services/test_sparse.py                                            798 B
  tests/unit/services/test_splitter.py                                          911 B
  tests/unit/services/test_style_signature.py                                  1847 B
  tests/unit/services/test_tagger.py                                           1444 B
  tests/unit/services/test_writing_reference.py                                4110 B
  tests/unit/test_mcp_server.py                                                1934 B
  tests/unit/test_public_fixture.py                                            1230 B
  tests/unit/test_rerank_config.py                                             1461 B
  tests/unit/utils/test_epub.py                                                1687 B
  tests/unit/utils/test_text.py                                                2402 B
  tests/unit/utils/test_text_encoding.py                                       1803 B
  tests/马之途.txt                                                               34149 B

[.]
  uv.lock                                                                    474383 B
```
