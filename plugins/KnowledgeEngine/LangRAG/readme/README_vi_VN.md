#LangRAG

Plugin Công cụ RAG (Thế hệ tăng cường truy xuất) cho LangBot.

Trên phiên bản Core hỗ trợ tìm kiếm toàn văn không cần vectơ, hãy để trống mô hình nhúng khi tạo cơ sở tri thức. Các cơ sở tri thức dùng vectơ hiện có vẫn giữ nguyên cấu hình.

## Đặc trưng

- **Phân tích tài liệu tích hợp** · PDF, DOCX, HTML/HTM, Markdown, TXT, PNG, JPEG, WebP, GIF, BMP, TIFF
-**Chiến lược nhiều chỉ mục**- Phân chia phẳng, phân chia cha-con, các cặp Hỏi & Đáp do LLM tạo
-**Truy xuất linh hoạt**- Tìm kiếm vectơ, toàn văn bản hoặc kết hợp
-**Viết lại truy vấn**- Chiến lược HyDE, Multi-Query, Step-Back để cải thiện khả năng thu hồi
-**Phân đoạn có thể định cấu hình**- Phân tách ký tự đệ quy với kích thước khối tùy chỉnh và chồng chéo
-**Phân đoạn nhận biết phần**- Khi có sẵn các phần có cấu trúc, việc phân chia sẽ giữ nguyên các tiêu đề, thông tin trang và ranh giới bảng
-**Mở rộng ngữ cảnh**- Tùy chọn nối thêm các đoạn liền kề xung quanh mỗi lần truy cập để có ngữ cảnh truy xuất phong phú hơn
- **Quản lý tài liệu** - Xóa các đoạn đã lập chỉ mục theo tài liệu

## Ngành kiến ​​​​trúc

```
┌─────────────────────────────────┐
│         LangBot Core            │
│  (Text index / Vector store)    │
└──────────┬──────────────────────┘
           │ RPC (IPC)
┌──────────▼──────────────────────┐
│          LangRAG                │
│  ┌───────────────────────────┐  │
│  │    Knowledge Engine       │  │
│  │  Parse → Chunk → [Embed] │  │
│  │      → Store / Search    │  │
│  └───────────────────────────┘  │
└─────────────────────────────────┘
```

## Luồng nhập

LangRAG trích xuất văn bản, các mục và bảng từ tệp đã tải lên rồi lập chỉ mục theo phương thức đã chọn. Khi chỉnh sửa tài liệu, LangRAG dùng nội dung Markdown do LangBot cung cấp. Sau khi nâng cấp, bạn có thể tiếp tục dùng các chỉ mục hiện có mà không cần cài đặt hoặc gỡ bỏ plugin phân tích.

## Cấu hình

### Sáng tạo cơ sở tri thức

| Tham số | Mô tả | Mặc định |
|----------|-------------|----------|
| `embedding_model_uuid` | Mô hình nhúng cho chỉ mục vectơ | Để trống để tìm kiếm toàn văn |
|`loại_chỉ mục`| Chiến lược chỉ mục:`chunk`,`parent_child`hoặc`qa`|`đoạn`|
|`chunk_size`| Ký tự trên mỗi đoạn | 512 |
|`chồng chéo`| Chồng chéo giữa các khối | 50 |
|`parent_chunk_size`| Kích thước khối gốc (chỉ parent_child) | 2048 |
|`child_chunk_size`| Kích thước khối con (chỉ parent_child) | 256 |
|`qa_llm_model_uuid`| LLM để tạo Q&A (chỉ qa) | - |
|`câu hỏi_per_chunk`| Câu hỏi để tạo mỗi đoạn (chỉ qa) | 1 |

### Truy xuất

| Tham số | Mô tả | Mặc định |
|----------|-------------|----------|
|`top_k`| Số kết quả trả về | 5 |
| `search_type` | Chế độ tìm kiếm (`full_text`, `vector`, `hybrid`, `auto`) | `full_text` khi không có mô hình, `hybrid` khi bật tìm kiếm vectơ trên giao diện mới, `vector` cho kho vectơ cũ chưa lưu chế độ |
| `query_rewrite` | Chiến lược viết lại (`off`, `keywords`, `hyde`, `multi_query` hoặc `step_back`) | `off` |
|`viết lại_llm_model_uuid`| LLM để viết lại truy vấn (khi bật tính năng viết lại) | - |
|`cửa sổ bối cảnh`| Số khối liền kề để nối xung quanh mỗi lần truy cập | 0 |

## Chiến lược chỉ số

Mọi chiến lược đều có thể dùng trực tiếp chỉ mục toàn văn. Chỉ khi có mô hình nhúng, hệ thống mới tạo vectơ cho đoạn văn, câu hỏi hoặc truy vấn đã viết lại.

-**chunk**- Phân chia phẳng mặc định. Chia tài liệu thành các phần có kích thước cố định và nhúng trực tiếp từng phần. Khi có sẵn các phần của trình phân tích cú pháp, các khối được tạo theo từng phần thay vì làm phẳng toàn bộ tài liệu.
-**parent_child**- Phân chia hai cấp độ. Chia thành các khối cha mẹ lớn, sau đó là các khối con nhỏ hơn. Nhúng các đoạn con nhưng trả về văn bản gốc để có ngữ cảnh phong phú hơn. Khi có sẵn các phần của trình phân tích cú pháp, các phần được sử dụng làm ranh giới gốc tự nhiên.
-**qa**- Các cặp Hỏi & Đáp do LLM tạo. Văn bản phân đoạn, sử dụng LLM để tạo các cặp câu hỏi-câu trả lời trên mỗi phân đoạn và nhúng các câu hỏi. Khi có sẵn các phần của trình phân tích cú pháp, quá trình tạo Hỏi & Đáp cũng sẽ nhận biết theo phần.

## Viết lại truy vấn

- **keywords** bổ sung tối đa sáu từ khóa do mô hình đề xuất cho tìm kiếm toàn văn hoặc tìm kiếm kết hợp. Nếu mô hình không khả dụng hoặc không có từ khóa phù hợp, hệ thống sẽ dùng câu hỏi gốc.
-**hyde**- Nhúng tài liệu giả định. Tạo câu trả lời giả định cho truy vấn, sau đó nhúng câu trả lời đó để truy xuất.
-**multi_query**- Tạo 3 biến thể truy vấn, tìm kiếm với mỗi biến thể và hợp nhất các kết quả theo điểm.
-**step_back**- Tạo câu hỏi và tìm kiếm trừu tượng hơn bằng cả truy vấn gốc và truy vấn trừu tượng.

## Nhận dạng hình ảnh và OCR

Để nhận dạng nội dung của tệp PDF đã quét và hình ảnh, hãy bật tính năng phân tích hình ảnh và chọn mô hình thị giác trong phần cài đặt cơ sở tri thức. Nếu chưa chọn mô hình, bạn chỉ có thể tìm ảnh tải lên riêng lẻ theo tên tệp.

## Phát triển

```bash
pip install -r requirements.txt
cp .env.example .env
```

Định cấu hình`DEBUG_RUNTIME_WS_URL`và`PLUGIN_DEBUG_KEY`trong`.env`, sau đó khởi chạy bằng trình gỡ lỗi IDE của bạn.

## Liên kết

- [Tài liệu về LangBot](https://langbot.app/docs/)
