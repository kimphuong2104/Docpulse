# DocPulse

DocPulse là một workspace tài liệu kiểu trang và block, kèm hỏi đáp có dẫn nguồn trên đúng phần người dùng được đọc. PostgreSQL 16 với pgvector giữ trang, hàng đợi và chỉ mục. Request của người dùng chỉ xác thực, kiểm tra quyền, lưu trang và stream câu trả lời. Process worker tách file, cắt đoạn và gọi embedding.

Có hai chỉ mục trên cùng một database:

- **Workspace.** Trang, block, thành viên, file `.pdf`, `.docx`, `.pptx` và `.md` đính kèm. Tìm trong `page_chunks`, luôn lọc `workspace_id` và các trang user được đọc.
- **Kho tài liệu.** Docling chuyển PDF, Word, PowerPoint và Markdown thành Markdown, embed vào `chunks`. Dùng cho `POST /ingest` và `POST /query`.

## Chạy local

```bash
cp .env.example .env
```

Điền `EMBEDDING_API_KEY` và `LLM_API_KEY`. Trong Compose, `DATABASE_URL` của API và worker được ghi đè để trỏ tới hostname `db`. `init.sql` chỉ chạy khi volume Postgres được tạo lần đầu. Database đã có dữ liệu thì áp migration sau bằng `psql` vào đúng database.

```bash
docker compose up --build -d
```

| Biến | Việc |
| :--- | :--- |
| `POSTGRES_PORT` | Cổng Postgres trên máy host. Mặc định `5435`. |
| `API_PORT` | Cổng API trên máy host. Đổi khi `8000` đã bị chiếm. |
| `WEB_PORT` | Cổng giao diện. Mặc định `8088`. |
| `MAX_UPLOAD_MB` | Trần kích thước file. Mặc định 25 MB. |
| `EMBEDDING_MODEL` | Mặc định `gemini-embedding-001`, 3072 chiều. |
| `LLM_MODEL` | Mặc định `gemini-2.5-flash`. |
| `JWT_SECRET` | Ký access token. Đổi trước khi chạy ngoài máy cá nhân. |
| `ACCESS_TTL_SECONDS` | Tuổi access token. Mặc định 900. |
| `REFRESH_TTL_SECONDS` | Tuổi refresh token. Mặc định 14 ngày. |
| `RABBITMQ_URL` | AMQP của worker và API. Trong Compose là `amqp://docpulse:docpulse@rabbitmq:5672/%2F`. |
| `REDIS_URL` | Redis Pub/Sub cho trạng thái index. Trong Compose là `redis://redis:6379/0`. Cổng host mặc định `6380` vì `6379` thường đã bị chiếm. |
| `OTEL_ENABLED` | `1` thì xuất trace OTLP. `0` tắt exporter. |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | Mặc định `http://jaeger:4317`. |
| `MINIO_ENDPOINT` | Host nội bộ của API và worker. Trong Compose là `minio:9000`. |
| `MINIO_PUBLIC_ENDPOINT` | Host ghi trong Pre-signed URL để trình duyệt mở được. Mặc định `localhost:9000`. |
| `MINIO_ACCESS_KEY` | Access key của MinIO. |
| `MINIO_SECRET_KEY` | Secret key của MinIO. |
| `MINIO_BUCKET` | Bucket file. Mặc định `docpulse-files`. Image service `minio` là bản MinIO của Chainguard vì image `minio/minio` trên Docker Hub không còn pull công khai. |

- Giao diện: `http://localhost:8088`
- Swagger: `http://localhost:${API_PORT:-8000}/docs`
- Health: `GET /health`
- RabbitMQ management: `http://localhost:15672` (user `docpulse`)
- Jaeger: `http://localhost:16686`

Bảy service: `db` (`pgvector/pgvector:pg16`), `rabbitmq` (`rabbitmq:3-management-alpine`), `redis` (`redis:7-alpine`), `jaeger` (`jaegertracing/all-in-one`), `api` (uvicorn), `worker` (`python -m app.worker`, cùng image với API), `web` (Nginx phục vụ SPA). Thư mục `backend/app` được mount read-only vào API và worker. Process không có `--reload`, nên sửa Python xong cần restart container tương ứng. Sửa frontend cần build lại image `web`.

## Giao diện

React, Vite, React Router. Nginx gửi `/api/` tới API và `/api/ws/` với `Upgrade` cho WebSocket. Buffering trên proxy API tắt để token SSE không bị giữ lại.

| Đường dẫn | Màn |
| :--- | :--- |
| `/` | Landing |
| `/login`, `/register` | Đăng nhập, tạo tài khoản và workspace |
| `/w/:slug` | Home: trang, task, hoạt động |
| `/w/:slug/p/:pageId` | Editor, cột AI, kéo thả file |
| `/w/:slug/system` | Hàng đợi, dead letter, heartbeat worker, độ trễ AI |
| `/w/:slug/settings` | Thành viên, API key, hạn mức token |

Phiên nằm trong `localStorage`. Access hết hạn thì client gọi refresh một lần. Nhiều request 401 cùng lúc dùng chung một lần refresh, tránh xoay token song song.

Đăng ký tạo workspace, vai trò owner, vài trang và task khởi đầu, rồi xếp các trang đó vào outbox để index. Slug lấy từ tên tổ chức.

Trong trang đang viết:

- `/file` hoặc `/pdf`, nút `+`, hoặc thả file vào trang: xin Pre-signed PUT, trình duyệt tải thẳng lên MinIO, rồi `complete` tạo block trên trang đó.
- **Import** cạnh New Page: mỗi `.pdf`, `.docx`, `.pptx` hoặc `.md` thành một trang mới, cùng luồng Pre-signed URL.
- Kẹp giấy trong cột AI: gắn tài liệu vào câu hỏi hiện tại. Các `page_id` đó được cộng vào phạm vi tìm kiếm.

Thẻ file hiện tên, dung lượng và phần trăm upload. Bấm tên file để lấy Pre-signed GET và mở object trên MinIO. Sau đó là `Parsing…` hoặc `Indexed` kèm số chunk. Worker tải object về, Docling tách tối đa 40 trang. Đoạn chữ mang `PDF page N`, nên trích dẫn `[n]` mở được đúng trang đó. File cũ còn trên đĩa local, không có `object_key`, worker vẫn đọc từ đường dẫn đó.

Cột AI stream qua SSE. Nội dung chỉ thành block khi bấm Accept. Lưu block gửi kèm `version`. Hai lần lưu lệch version thì API trả 409 và editor tải lại trang.

## Tài khoản và quyền

Mật khẩu là PBKDF2-HMAC-SHA256, 200.000 vòng, salt ngẫu nhiên, so bằng `hmac.compare_digest`. Access token là JWT HS256 do thư viện chuẩn ký, không dùng PyJWT. Refresh token là 64 ký tự hex, database chỉ giữ SHA-256. Mỗi lần refresh thu hồi token cũ và phát token mới. Đưa lại một refresh đã thu hồi thì mọi refresh còn hiệu lực của user đó bị thu hồi.

API key có dạng `dp_live_` cộng hex. Secret chỉ trả một lần lúc tạo. Database giữ hash. Gửi được bằng `Authorization: Bearer` hoặc `X-Api-Key`.

Ba vai trò ở cấp workspace:

| Vai trò | Việc được làm |
| :--- | :--- |
| Owner | Mời thành viên, tạo và thu hồi key, mọi việc của Editor |
| Editor | Sửa trang, import file, replay dead letter |
| Viewer | Đọc trang, tìm kiếm, hỏi AI |

Mọi thành viên đọc được các trang chưa archive trong workspace. Chưa có ACL từng trang.

Giới hạn tần suất nằm ở bảng `rate_buckets`: đăng nhập 20 lần/phút, đăng ký 10, upload 20, AI 15 lần/user/phút. Hạn mức token workspace mặc định 2.000.000, tính bằng tổng `usage_events` thành công. Hết hạn mức thì AI trả 429.

## Workspace: lưu trang và index

`save` một trang tăng `version` và, trong cùng transaction, ghi `outbox_events` loại `page.index.requested`. Import PDF ghi thêm `file.ingest.requested`. `POST /ingest` ghi `document.ingest.requested` cùng transaction với job. Cột `published_at` còn trống thì relay đưa event sang exchange `docpulse.events`: index vào queue `docpulse.index`, ingest vào `docpulse.ingest`. Khóa idempotency là `page.index:{page_id}:{version}:{16 ký tự hash}` hoặc `file.ingest:{file_id}` / `document.ingest:{job_id}`. File PDF đã có cùng SHA-256 thì job ingest kết thúc, không parse lại.

Worker consume message, claim đúng dòng outbox, rồi mới parse, chunk hoặc embed. Lỗi tạm thời được publish sang exchange `docpulse.retry`. Queue retry có TTL 5s, 30s, 120s, 600s, 900s hoặc 6 giờ, rồi dead-letter trở lại `docpulse.events`. Hết số lần thử thì message bị `nack` vào `docpulse.dlq` và dòng outbox thành `dead`. Replay `POST /workspaces/{slug}/outbox/{event_id}/replay` hoặc `POST /jobs/{job_id}/replay` đưa dòng về `pending` và publish lại. Broker tắt thì worker lấy việc trực tiếp bằng `FOR UPDATE SKIP LOCKED`.

Worker cắt văn bản trang, ghi `page_chunks` và `tsvector` trước, rồi embed. Mỗi bước là một span (`index.chunk`, `index.embed`, `pdf.parse`, `document.parse`, `llm.generate`). `traceparent` của request được lưu trong payload và gắn vào header AMQP, nên Jaeger nối được request với job. Access log ghi cùng `trace_id` đó. `OTEL_ENABLED=0` thì không xuất trace.

Trạng thái `Parsing…`, `Indexing…`, `Indexed` được publish lên Redis channel `docpulse:index`. API subscribe và đẩy WebSocket `{type: index_status}` tới trình duyệt đang mở trang. Lỗi hạn mức hoặc lỗi mạng tạm dùng backoff của queue retry. Thông báo hạn mức theo giờ đi vào queue 6 giờ. Dòng `processing` quá 10 phút được coi là kẹt, `published_at` bị xóa, rồi relay gửi lại.

Block gồm paragraph, heading, bullet, numbered, todo, quote, code, callout, divider, database và file. Block database có `source: tasks` thì editor vẽ task thật của workspace. Đổi trạng thái task đi theo Todo, In Progress, In Review, Completed.

Kênh realtime là `GET` nâng cấp thành WebSocket `/ws/{slug}/pages/{page_id}`. Client gửi `{type: auth, token}`. API kiểm tra quyền đọc trang rồi trả `{type: ready}`. Room nằm trong process API đang chạy. Lưu trang dùng version. `NOTIFY` trên kênh `docpulse_page` vẫn được phát khi xếp index. Vòng `LISTEN` trong API tắt. Trạng thái index realtime đi qua Redis Pub/Sub rồi WebSocket.

## Tìm kiếm và AI của workspace

`GET /workspaces/{slug}/search` nhận `q`, `scope` (`page`, `children`, `workspace`) và `page_id` tùy chọn. Lexical search dùng `ts_rank_cd` và `ts_headline`. Nếu một lần embed ngắn thành công và đã có vector, hai danh sách được hợp nhất bằng Reciprocal Rank Fusion:

```text
điểm = Σ 1 / (60 + thứ hạng)
```

k = 60. Một đoạn hạng cao ở tìm vector không xóa một đoạn chỉ mạnh ở từ khóa. Không embed được thì kết quả vẫn là keyword. Response ghi `mode` là `hybrid` hoặc `keyword`, và `score_kind` là `rrf`, `ts_rank` hoặc `title`.

`POST /workspaces/{slug}/ai/stream` nhận prompt, phạm vi, tối đa 8 `attachment_page_ids`, và `mode` là `answer` hoặc `edit`. Các id đó phải thuộc workspace và chưa archive. SSE phát `status`, `token`, `done`, `error`. Câu trả lời gắn `[Nguồn X]` đúng đoạn đã lấy. `mode=edit` trả `proposals`: `block_id`, nội dung cũ, nội dung đề xuất và lý do. Editor bấm Accept mới ghi block.

Cache ngữ nghĩa nằm trên Redis. Embedding của câu hỏi được so cosine trong đúng tập `page_id` mà request được đọc. Ngưỡng mặc định `0.95`, TTL mặc định một ngày. Hai phạm vi khác nhau không dùng chung một câu trả lời. Router chọn `LLM_MODEL_FAST` cho câu ngắn trong một trang, và `LLM_MODEL` cho câu dài, nhiều nguồn, phạm vi workspace hoặc đề xuất sửa block. Model đã dùng ghi vào `usage_events.model` và hiện trên System Monitor. Circuit mở 60 giây sau 3 lỗi model liên tiếp. Không có đoạn khớp thì response là một câu từ chối, `grounded: false`, và không gọi LLM.

## Kho tài liệu

`POST /ingest/upload-url` cấp Pre-signed PUT sau khi kiểm tra đuôi file và trần dung lượng. `POST /ingest/{job_id}/complete` đọc object, tính SHA-256 và ghi `document.ingest.requested` trong cùng transaction. `POST /ingest` vẫn nhận multipart và đẩy object vào cùng bucket. Định dạng nhận: `.pdf`, `.docx`, `.pptx`, `.md`. SHA-256 trùng file đã có thì job kết thúc `duplicate`, không embed lại. Worker consume queue `docpulse.ingest`, tải object về file tạm, rồi Docling chuyển thành Markdown. Chunk khoảng 900 ký tự, chồng 100, metadata JSONB có `filename`, `chunk_index`, `char_count`, `heading_path`. Trigger điền `tsv`. `GET /jobs/{job_id}/url` cấp Pre-signed GET khi object đã sẵn sàng.

Embedding 3072 chiều. HNSW dựng trên `(embedding::halfvec(3072)) halfvec_cosine_ops` vì index HNSW của kiểu `vector` chỉ tới 2000 chiều. GIN phục vụ lexical search.

`POST /query` tìm dense bằng cosine, lexical bằng `ts_rank_cd`, hợp nhất RRF với k = 60, rồi mở rộng chunk `i - 1` và `i + 1` trong cùng tài liệu trước khi gọi model. Điểm retrieval đo trên top 5 thô, trước bước mở rộng. Câu hỏi nối tiếp trong một session được viết lại thành câu độc lập. Lượt đầu không viết lại. Model chỉ thấy câu gốc và bốn lượt gần nhất. `POST /query` không có `session_id` không ghi chat, để script đánh giá không tạo session.

Lỗi embed tạm được retry. Hạn mức hoặc lỗi vĩnh viễn đánh `failed`. `POST /jobs/{id}/replay` xếp lại job failed nếu object còn trong MinIO hoặc file còn trên đĩa. Upload giới hạn 20 file mỗi phút theo địa chỉ client.

## Đánh giá

Bộ `backend/eval/eval_dataset.json`: 10 câu trên `sample_report.pdf`, 9 câu có đáp án và câu bẫy q20 không có gold.

| Cách tìm | Số câu | Mean Recall@5 | Hit Rate@5 |
| :--- | :--- | :---: | :---: |
| Hybrid, pgvector + tsvector + RRF | 10 | 90% | 90% (9/10) |

Chín câu có gold đạt Recall@5 = 1. q20 có tập gold rỗng nên recall bằng 0 và kéo trung bình xuống 90%.

```bash
cd backend
python -m eval.eval_recall
```

Script MultiHop-RAG đọc 609 bài và 2.556 câu, namespace `multihop`:

```bash
cd backend
python -m scripts.ingest_multihop_corpus
python -m eval.eval_recall ..\test_benchmark_multihop\eval_multihop.json both
```

Lần nạp đầy đủ có thể dừng khi hết hạn mức embedding trong ngày. README không ghi điểm Recall của bộ MultiHop.

## API workspace

Mọi route dưới đây, trừ auth, cần access token hoặc API key.

| Method | Path | Việc |
| :--- | :--- | :--- |
| POST | `/auth/register` | Tạo user, workspace, trang khởi đầu |
| POST | `/auth/login` | Access token, refresh token, user, workspace |
| POST | `/auth/refresh` | Xoay refresh token |
| POST | `/auth/logout` | Thu hồi refresh token |
| GET | `/workspaces/{slug}` | Tổng quan: thành viên, số trang đã index |
| GET | `/workspaces/{slug}/home` | Trang, task, hoạt động |
| GET | `/workspaces/{slug}/pages` | Cây trang |
| POST | `/workspaces/{slug}/pages` | Tạo trang |
| GET | `/workspaces/{slug}/pages/{page_id}` | Trang, block, trạng thái index |
| PATCH | `/workspaces/{slug}/pages/{page_id}` | Đổi tiêu đề |
| PUT | `/workspaces/{slug}/pages/{page_id}/blocks` | Lưu block theo version. 409 nếu lệch |
| POST | `/workspaces/{slug}/files` | Multipart `file`, `mode` (`attach`, `import`, `context`), `page_id` khi cần |
| GET | `/workspaces/{slug}/files/{file_id}` | Trạng thái file và số chunk |
| GET | `/workspaces/{slug}/search` | Hybrid hoặc keyword trong phạm vi được đọc |
| POST | `/workspaces/{slug}/ai/stream` | SSE câu trả lời và citation |
| GET | `/workspaces/{slug}/system` | Queue, dead letter, heartbeat, p50/p95, cache, token |
| POST | `/workspaces/{slug}/outbox/{event_id}/replay` | Chạy lại event failed hoặc dead |
| GET | `/workspaces/{slug}/members` | Thành viên |
| POST | `/workspaces/{slug}/members` | Mời theo email đã có tài khoản |
| GET | `/workspaces/{slug}/keys` | Danh sách key, không có secret |
| POST | `/workspaces/{slug}/keys` | Tạo key, trả secret một lần |
| POST | `/workspaces/{slug}/keys/{key_id}/revoke` | Thu hồi key |
| GET | `/workspaces/{slug}/tasks` | Task của workspace |
| PATCH | `/workspaces/{slug}/tasks/{task_id}` | Đổi trạng thái |
| GET | `/workspaces/{slug}/quota` | Token đã dùng, cache, độ trễ |
| WS | `/ws/{slug}/pages/{page_id}` | Auth rồi `{type: ready}`, ping/pong |

Mỗi request HTTP, trừ `/health`, ghi một dòng JSON: `trace_id`, method, path, status, milliseconds. `trace_id` lấy từ `X-Request-Id` hoặc được tạo mới và trả lại cùng header. Chưa gắn OpenTelemetry SDK.

## API kho PDF

Các route này thuộc pipeline tài liệu cũ và không đi qua RBAC workspace.

| Method | Path | Việc |
| :--- | :--- | :--- |
| GET | `/health` | Kiểm tra database |
| GET | `/documents` | File đã nạp và số chunk |
| DELETE | `/documents/{document_id}` | Xóa tài liệu và chunk |
| POST | `/ingest` | Xếp PDF, trả 202 |
| GET | `/jobs` | Job gần đây |
| GET | `/jobs/{job_id}` | Một job |
| GET | `/jobs/{job_id}/events` | SSE đến khi job xong |
| POST | `/jobs/{job_id}/replay` | Xếp lại job failed |
| POST | `/query` | Hybrid, viết lại câu hỏi, câu trả lời có nguồn |
| GET | `/sessions` | Danh sách session |
| POST | `/sessions` | Mở session |
| GET | `/sessions/{session_id}` | Session và tin nhắn |
| DELETE | `/sessions/{session_id}` | Xóa session |
| GET, POST, PATCH, PUT, DELETE | `/pages` | Editor trang cũ, không gắn workspace |

Ví dụ nạp và hỏi kho PDF:

```bash
curl -X POST "http://localhost:8000/ingest" \
  -F "file=@sample_report.pdf" \
  -F "namespace=default"

curl -X POST "http://localhost:8000/query" \
  -H "Content-Type: application/json" \
  -d "{\"question\": \"Tập Thâm Tâm truyện ngắn năm 2000 gồm bao nhiêu truyện?\", \"mode\": \"hybrid\", \"top_k\": 5}"
```

Đổi cổng cho khớp `API_PORT`.

## Schema

`backend/init.sql` tạo schema cho volume mới. Database đã chạy thì dùng:

- `backend/migrations/002_platform.sql` — user, refresh token, workspace, member, outbox, `page_chunks`, trạng thái index, task, API key, usage, rate bucket, heartbeat, cache AI.
- `backend/migrations/003_files.sql` — `workspace_files`.
- `backend/migrations/004_broker.sql` — `outbox_events.published_at`.
- `backend/migrations/005_object_storage.sql` — `object_key`, `mime_type`, `upload_status` trên `workspace_files`; `object_key` và `upload_ready` trên `ingestion_jobs`. Mở `kind` cho `docx` và `pptx`.
- `backend/migrations/006_ai_router.sql` — `usage_events.model`.

Nhóm bảng chính: `users`, `refresh_tokens`, `workspaces`, `workspace_members`, `workspace_pages`, `workspace_blocks`, `workspace_files`, `workspace_tasks`, `outbox_events`, `page_chunks`, `page_index_state`, `documents`, `chunks`, `ingestion_jobs`, `chat_sessions`, `chat_messages`, `usage_events`, `ai_cache`, `api_keys`.

## Script local

`DATABASE_URL` phải trỏ tới cổng Postgres đã publish ra host.

```bash
cd backend
python -m app.ingest ..\sample_report.pdf
python -m app.ingest ..\test_benchmark_multihop\pdfs --namespace multihop
python -m app.rag "Trong tập Thơ Thâm Tâm ấn hành năm 1988, bài thơ sớm nhất ghi năm nào?"
python -m eval.eval_recall
```

## Bố cục mã

```text
backend/app/main.py            API kho PDF và middleware trace
backend/app/routes_platform.py Auth, workspace, file, search, AI, WebSocket
backend/app/accounts.py        User, RBAC, trang, task, key
backend/app/pages.py           Block và version
backend/app/files.py           Pre-signed URL và metadata file workspace
backend/app/storage.py         MinIO: ký URL, ghi object, SHA-256
backend/app/indexing.py        Outbox, chunk, embed, dead letter
backend/app/runtime.py         Search có lọc quyền và SSE
backend/app/worker.py          Vòng lặp job tài liệu và job trang
backend/app/ingest.py          Docling, chunk, embed kho tài liệu
backend/app/rag/               Retrieve, RRF, viết lại câu hỏi, generate
backend/app/security.py        Mật khẩu, JWT, redact
frontend/src/app/              Route, shell, hộp tìm kiếm
frontend/src/screens/          Landing, auth, home, editor, system, settings
```
