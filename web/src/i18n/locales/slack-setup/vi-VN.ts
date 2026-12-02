export default {
  permissionsHint:
    'Yêu cầu quyền về tin nhắn, kênh, người dùng, tệp và biểu cảm. Đăng ký các sự kiện chỉnh sửa/xóa, biểu cảm, thành viên, cập nhật kênh, App Home và vòng đời ứng dụng; bật callback cho nút/biểu mẫu. Phản hồi trong kênh vẫn cần @mention. Ứng dụng đã có cần cập nhật đăng ký sự kiện và cài đặt lại sau khi thêm scope.',
  title: 'Thiết lập nhanh Slack',
  description:
    'Tạo và cấu hình ứng dụng Slack, cấp quyền cài đặt, rồi điền thông tin xác thực của adapter.',
  saveFirst: 'Hãy tạo bản nháp bot trước, rồi mở trợ lý này.',
  generate: 'Tạo App Configuration Token',
  name: 'Tên ứng dụng',
  redirect: 'URL quay lại OAuth',
  webhook: 'URL Webhook',
  redirectHint:
    'Chỉ trình duyệt của bạn cần truy cập được URL này. Hỗ trợ HTTPS hoặc http://localhost; không cần webhook sự kiện công khai.',
  webhookHint:
    'Dùng URL HTTPS công khai của bạn và giữ nguyên đường dẫn /bots/….',
  create: 'Tạo và cấu hình',
  creating: 'Đang tạo và cấu hình ứng dụng…',
  authorizing: 'Đang hoàn tất cấp quyền…',
  waiting:
    'Ứng dụng đã được cấu hình. Hãy cấp quyền cài đặt trong Slack, rồi quay lại đây.',
  authorize: 'Cấp quyền trong Slack',
  appTokenHint:
    'Socket Mode cũng cần App-Level Token. Trong Basic Information → App-Level Tokens, hãy tạo token với connections:write và dán vào bên dưới.',
  openApp: 'Mở cài đặt ứng dụng',
  failed: 'Thiết lập thất bại:',
  appCreated:
    'Đã tạo một ứng dụng. Thử lại sẽ tạo thêm ứng dụng khác; bạn có thể quản lý ứng dụng hiện có trong Slack:',
  retry: 'Bắt đầu thiết lập mới',
  success:
    'Đã cấp quyền xong. Hãy áp dụng thông tin xác thực bên dưới, rồi lưu cấu hình bot.',
  apply: 'Điền cấu hình adapter',
};
