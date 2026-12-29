# Nhóm tác nhân

## Dự án, nhiệm vụ và cách phối hợp

Mã plugin chính thức là `langbot-team/AgentTeam`. Nếu phiên bản cũ có tác giả khác, hãy đợi các tác vụ đang chờ và đang chạy hoàn tất, lưu kết quả rồi vô hiệu hóa bản cũ nhưng giữ lại lịch sử. Cài riêng bản chính thức và xác nhận quyền. Bảng, thư mục làm việc và quyền không tự động chuyển sang bản mới.

Sau khi nâng cấp, hãy cấp quyền `agent.delegation.submit` và `agent.delegation.receipt` cho bản cài đặt này. Core nhận trực tiếp các nhiệm vụ mới của tác nhân. Nếu tiện ích khởi động lại hoặc mất phản hồi, bảng sẽ tự kiểm tra trạng thái và kết quả của cùng lượt chạy. Quy trình và các tác vụ đã lên lịch vẫn do bộ lập lịch xử lý.

Thành viên có quyền quản lý tài nguyên dùng chung bảng của bản cài đặt. Dự án và nhiệm vụ độc lập với nhóm. Chọn tác nhân, quy trình hoặc nhóm. Sau khi tạo thẻ, hãy giao việc riêng để bắt đầu thực thi.

Trưởng nhóm có thể kiểm tra kết quả từng vòng và quyết định bước tiếp theo. Khi bật chuyển giao trực tiếp, các thành viên chuyển việc cho nhau trong danh sách cho phép và báo cho trưởng nhóm khi gặp ngoại lệ. Trưởng nhóm vẫn kiểm tra kết quả và có thể yêu cầu làm lại trong giới hạn đã đặt. Khi thực thi thành công, hệ thống tự động đánh dấu nhiệm vụ đã hoàn thành.

## Trạng thái nhiệm vụ

Trong chi tiết nhiệm vụ, bạn có thể chọn Cần làm (`todo`), Đang thực hiện (`in_progress`) hoặc Đã hoàn thành (`done`). Việc đổi trạng thái chỉ cập nhật bảng, không khởi chạy, thử lại, hủy lượt chạy, tạo bản ghi thực thi hay gửi thông báo. Trạng thái bị khóa trong khi chờ đến lượt, gửi yêu cầu, thực thi, điều phối nhóm hoặc chờ trưởng nhóm xử lý bình luận. Đánh dấu hoàn thành thủ công vẫn giữ lịch sử chạy, kể cả lỗi.

## Thực thi và hàng đợi

Thiết lập công việc định kỳ trong lịch tác vụ của Core. Giới hạn của bảng và giới hạn từng tác nhân áp dụng riêng. Đặt bộ xử lý từ 1 đến 64 lượt chạy đồng thời hoặc 0 để không giới hạn. Các yêu cầu đến cùng tác nhân trong cùng không gian làm việc và tiến trình Core chia sẻ giới hạn này. Nhật ký hiển thị trạng thái chờ trong hàng đợi. Thời gian chờ được tính vào thời hạn thực thi. Mở sự kiện để xem tóm tắt, không hiển thị tham số hoặc kết quả công cụ. Xóa thẻ vẫn giữ lịch sử trong Core.

Công cụ trò chuyện dành cho nhiệm vụ nhóm. Chọn tác nhân riêng hoặc quy trình trực tiếp trên bảng. Dùng Runner hỗ trợ `schedule.triggered`. Đăng nhập bằng tài khoản thành viên để tạo tác vụ tác nhân độc lập trong lịch của Core. Chọn tác nhân thuộc nhóm đích và đánh dấu rõ các công cụ tìm nhóm, tạo và giao nhiệm vụ. Chọn tất cả công cụ không tự cấp quyền chạy theo lịch. Tác nhân chỉ thấy nhóm mình tham gia. Mỗi lần kích hoạt, tạo một nhiệm vụ chính, giao việc rồi trả ngay mã AT. Chờ kết quả trong cùng lượt có thể chiếm mất suất chạy duy nhất. Tiện ích tổng hợp kết quả trong nền và cập nhật bảng.

Bảng cho phép 1–8 lượt giao việc đồng thời, mặc định là 8. Nhiệm vụ chờ tự bắt đầu khi có chỗ. Hủy chờ vẫn giữ thẻ. WebUI kiểm tra liên kết đến tác nhân, quy trình và lịch tác vụ theo quyền của không gian làm việc.

## Dùng công cụ của plugin khác cho nhiệm vụ nhóm

Cấp `schedule.plugin_tools` cho Agent Team. Trong `delegated_plugin_tools`, thêm từng mục theo dạng `author/plugin:tool_name`, ví dụ `example/Notes:find_note`. Danh sách mặc định trống và chứa tối đa 25 mục. Hãy dùng phiên bản Core, SDK và Plugin Runtime tương thích. SDK cũ sẽ không yêu cầu các công cụ này.

Plugin cung cấp trong cùng không gian làm việc phải khai báo tên trong `spec.permissions.scheduled_tools`. Chọn rõ công cụ cho từng tác tử và cấp `plugin_tools` cho Runner. Chọn tự động không cấp quyền chạy theo lịch. Cài đặt áp dụng cho trưởng nhóm và thành viên. Thẻ tác tử độc lập và quy trình giữ nguyên lựa chọn riêng.

Mặc định LongTermMemory và PowerContext tách bộ nhớ theo từng thẻ. Muốn chia sẻ, hãy chọn cùng dự án và đặt **Memory** thành **Shared in project** trên từng thẻ tin cậy trước khi giao việc. Có thể dùng sandbox riêng cho từng thẻ. Chỉ chia sẻ sandbox sẽ không chia sẻ bộ nhớ. Cả hai plugin đều dùng phạm vi do Host xác minh. Tính năng truy xuất tự động được điều khiển lần lượt bằng `auto_recall_enabled` và `auto_recall`. Plugin cần quyền `agent.context` và `agent.context.query`, còn thành viên cần quyền dùng công cụ đọc.

## Tám công cụ trò chuyện

Kiểm tra quyền cài đặt. Chỉ cấp công cụ cần thiết cho tác nhân đáng tin cậy và cấp `plugin_tools` cho Runner. Core cung cấp vai trò qua `agent.context` cho Runner đọc lời nhắc của hệ thống. Vai trò không cấp thêm quyền. Chọn ID nhóm theo nhiệm vụ của nhóm và thành viên. Hỏi người dùng nếu chưa rõ.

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

Khi bật thông báo, bot chỉ gửi mã và trạng thái tác vụ. Không thông báo khi gỡ lỗi, không xác định được nguồn hoặc cần chọn luồng thảo luận. Nếu chưa rõ lệnh đã được gửi hay chưa, hãy kiểm tra lịch trước khi thử lại.
