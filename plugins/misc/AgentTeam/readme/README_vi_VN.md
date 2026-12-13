# Nhóm tác nhân

## Dự án, nhiệm vụ và cách phối hợp

Mở **Công việc của tôi** để xem kết quả chờ duyệt và nhiệm vụ cần xử lý. Thành viên có quyền quản lý tài nguyên dùng chung bảng của bản cài đặt. Dự án và nhiệm vụ độc lập với nhóm. Khi tạo nhiệm vụ, chọn tác nhân, quy trình hoặc nhóm. Tạo thẻ chưa bắt đầu thực thi. Tác nhân có thể làm việc độc lập, còn quy trình chạy theo các bước đã định.

Có thể để trưởng nhóm phân công hoặc cho phép các thành viên trực tiếp chuyển việc cho nhau trong danh sách đã duyệt. Trưởng nhóm xử lý ngoại lệ và người dùng nghiệm thu kết quả. Mở cấu hình bộ xử lý từ danh sách thành viên.

## Thực thi và hàng đợi

Thiết lập công việc định kỳ trong lịch tác vụ của Core. Giới hạn của bảng và giới hạn từng tác nhân áp dụng riêng. Đặt bộ xử lý từ 1 đến 64 lượt chạy đồng thời hoặc 0 để không giới hạn. Các yêu cầu đến cùng tác nhân trong cùng không gian làm việc và tiến trình Core chia sẻ giới hạn này. Nhật ký hiển thị trạng thái chờ trong hàng đợi. Thời gian chờ được tính vào thời hạn thực thi. Mở sự kiện để xem tóm tắt, không hiển thị tham số hoặc kết quả công cụ. Xóa thẻ vẫn giữ lịch sử trong Core.

Công cụ trò chuyện dành cho nhiệm vụ nhóm. Chọn tác nhân riêng hoặc quy trình trực tiếp trên bảng. Dùng Runner hỗ trợ `schedule.triggered`. Đăng nhập bằng tài khoản thành viên để tạo tác vụ tác nhân độc lập trong lịch của Core. Chọn tác nhân thuộc nhóm đích và đánh dấu rõ các công cụ tìm nhóm, tạo và giao nhiệm vụ. Chọn tất cả công cụ không tự cấp quyền chạy theo lịch. Tác nhân chỉ thấy nhóm mình tham gia. Mỗi lần kích hoạt, tạo một nhiệm vụ chính, giao việc rồi trả ngay mã AT. Chờ kết quả trong cùng lượt có thể chiếm mất suất chạy duy nhất. Tiện ích tổng hợp kết quả bất đồng bộ để người dùng duyệt trên bảng.

Bảng cho phép 1–8 lượt giao việc đồng thời, mặc định là 8. Nhiệm vụ chờ tự bắt đầu khi có chỗ. Hủy chờ vẫn giữ thẻ. WebUI kiểm tra liên kết đến tác nhân, quy trình và lịch tác vụ theo quyền của không gian làm việc.

## Mười công cụ trò chuyện

Kiểm tra quyền cài đặt. Chỉ cấp công cụ cần thiết cho tác nhân đáng tin cậy và cấp `plugin_tools` cho Runner. Core cung cấp vai trò qua `agent.context` cho Runner đọc lời nhắc của hệ thống. Vai trò không cấp thêm quyền. Chọn ID nhóm theo nhiệm vụ của nhóm và thành viên. Hỏi người dùng nếu chưa rõ. Bật sự kiện của tiện ích trên bot nhận tin.

| Công cụ | Mục đích |
| --- | --- |
| `agent_team_list_teams` | Xem các nhóm và thành viên khả dụng |
| `agent_team_create_task` | Tạo tác vụ |
| `agent_team_create_subtask` | Tạo tác vụ con độc lập |
| `agent_team_supplement_task` | Bổ sung yêu cầu trước khi bắt đầu |
| `agent_team_dispatch_task` | Chạy sau khi có yêu cầu rõ ràng |
| `agent_team_list_tasks` | Xem việc mình tạo tại đây, dùng `needs_me` để lọc việc cần xử lý |
| `agent_team_get_task` | Xem tiến độ và kết quả được phép đọc |
| `agent_team_comment_task` | Bình luận chung, có thể yêu cầu trưởng nhóm xem lại |
| `agent_team_accept_task` | Lấy cụm từ để nghiệm thu |
| `agent_team_revise_task` | Lấy cụm từ để yêu cầu sửa |

Sau khi kiểm tra kết quả hoặc yêu cầu sửa, chính người gửi ban đầu phải trả lời cùng bot trong cuộc trò chuyện gốc trong **10 phút**. Chỉ gửi nguyên văn một cụm được cung cấp, chẳng hạn `AT-002 ACCEPT 12AB34CD` hoặc `AT-002 REVISE 12AB34CD`, với mã dùng một lần thực tế. Yêu cầu mới thay thế xác nhận cũ. Hãy hoàn thành việc con liên kết và đợi xét duyệt. Dùng bảng cho kết quả chưa đầy đủ hoặc việc đã bàn giao qua bảng. Tác nhân theo lịch không thể xác nhận thay bạn.

Khi bật thông báo, bot chỉ gửi mã và trạng thái tác vụ. Không thông báo khi gỡ lỗi, không xác định được nguồn hoặc cần chọn luồng thảo luận. Nếu chưa rõ lệnh đã được gửi hay chưa, hãy kiểm tra lịch trước khi thử lại.
