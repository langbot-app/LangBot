export default {
  managerRequired:
    'Quản lý quyền cần resource.manage. Chỉ tài khoản có thể xác nhận cấp quyền; khóa API chỉ có thể thu hồi quyền hiện có.',
  title: 'Quyền của plugin',
  compatibilityNote:
    'Plugin này không khai báo quyền cần dùng. Để tương thích ngược, plugin nhận các năng lực cũ bên dưới; bạn có thể tắt từng mục sau đó.',
  statusPending: 'Chờ cấp quyền',
  statusNone: 'Không cần quyền',
  grant: 'Cấp quyền',
  pendingHint: 'Plugin sẽ bị tắt cho đến khi bạn cấp quyền.',
  confirmTitle: 'Cấp quyền cho plugin',
  highlightedList: 'Lưu ý: {{items}}',
  listSeparator: ', ',
  grantCount: 'Cấp {{count}} quyền',
  undeclared: 'Chưa khai báo quyền',
  pending: 'Cần xác nhận quyền',
  saved: 'Đã lưu quyền',
  failed: 'Không thể cập nhật quyền',
  retry: 'Thử lại',
  revoke: 'Thu hồi',
  dangerous: 'Nguy hiểm',
  sendsMessages: 'Gửi tin nhắn bot',
  sameAs: 'Tương đương thao tác không gian làm việc {{operations}}',
  requires: 'Yêu cầu {{permissions}}',
  review: 'Xem xét',
  reviewLabel: 'Xem xét quyền',
  confirmDescription:
    'Cấp các quyền đã chọn cho bản cài đặt plugin này. Quyền nguy hiểm và gửi tin nhắn bot được đánh dấu riêng.',
  grantInPlugin: 'Cấp thao tác này trong quyền plugin trước',
  workspaceOperations: 'Thao tác không gian làm việc',
  capabilities: 'Khả năng của plugin',
  granted: 'Đã cấp',
  grantedCount: 'Đã cấp {{granted}} / {{total}}',
  empty: 'Plugin này không yêu cầu quyền nào.',
  pendingCount: '{{count}} plugin đang chờ xác nhận quyền',
  searchPlaceholder: 'Tìm theo tên hoặc ID…',
  selectAll: 'Chọn tất cả',
  noResults: 'Không có quyền phù hợp',
  willGrant: 'Sẽ cấp',
  willRevoke: 'Sẽ thu hồi',
  selectedCount: 'Đã chọn {{count}}',
  pendingChanges: '+{{added}} cấp, −{{removed}} thu hồi',
  newGrants: 'Sẽ cấp {{count}} quyền',
  alsoRevoking: 'Đồng thời thu hồi {{count}} quyền.',
  capabilityGroup: {
    bot: 'Bot',
    models: 'Mô hình',
    knowledge: 'Tri thức',
    storage: 'Lưu trữ',
    extensions: 'Plugin và MCP',
    runtime: 'Môi trường chạy',
    other: 'Khác',
  },
  capability: {
    langbot_info: {
      label: 'Phiên bản LangBot',
      description: 'Đọc phiên bản LangBot',
    },
    bot_read: { label: 'Đọc bot', description: 'Liệt kê bot và đọc chi tiết' },
    agent_context_query: {
      label: 'Đọc truy vấn hiện tại',
      description:
        'Đọc câu hỏi hoặc tóm tắt nhiệm vụ, danh tính trò chuyện đã xác minh và mã cơ sở kiến thức mà plugin được phép dùng.',
    },
    agent_context: {
      label: 'Ngữ cảnh tác nhân',
      description:
        'Bổ sung ngữ cảnh hệ thống cho lượt này mà không cấp quyền dùng công cụ.',
    },
    bot_message_send: {
      label: 'Gửi tin nhắn bot',
      description: 'Gửi tin nhắn qua bot của không gian',
    },
    bot_platform_api: {
      label: 'API nền tảng',
      description: 'Gọi API gốc của nền tảng IM qua bot',
    },
    models_read: {
      label: 'Đọc mô hình',
      description: 'Liệt kê các mô hình đã cấu hình',
    },
    models_invoke: {
      label: 'Gọi mô hình',
      description: 'Gọi mô hình LLM, embedding và rerank',
    },
    storage_plugin: {
      label: 'Lưu trữ plugin',
      description: 'Đọc và ghi lưu trữ riêng của plugin',
    },
    storage_workspace: {
      label: 'Lưu trữ không gian',
      description: 'Đọc và ghi lưu trữ dùng chung',
    },
    knowledge_read: {
      label: 'Đọc tri thức',
      description: 'Liệt kê và truy xuất cơ sở tri thức',
    },
    knowledge_vector: {
      label: 'Kho vector',
      description: 'Ghi, tìm kiếm và xóa vector',
    },
    knowledge_parser: {
      label: 'Trình phân tích tài liệu',
      description: 'Liệt kê và gọi trình phân tích',
    },
    config_read: {
      label: 'Đọc tệp cấu hình',
      description: 'Đọc tệp cấu hình đã tải lên',
    },
    plugin_tools: {
      label: 'Công cụ plugin',
      description: 'Liệt kê và gọi công cụ của plugin khác',
    },
    mcp: { label: 'MCP', description: 'Gọi công cụ và đọc tài nguyên MCP' },
    sandbox: { label: 'Sandbox', description: 'Xin sandbox Box và chạy mã' },
    schedule_plugin_tools: {
      label: 'Công cụ plugin cho tác vụ theo lịch',
      description:
        'Cho phép tác tử theo lịch dùng các công cụ được chọn rõ ràng từ những plugin chỉ định. Mỗi công cụ chạy với quyền của plugin cung cấp công cụ đó.',
    },
    schedule_sandbox: {
      label: 'Công cụ sandbox cho tác vụ theo lịch',
      description:
        'Cho phép plugin lên lịch để tác tử chạy lệnh hoặc xử lý tệp bằng các công cụ đã được cấp phép trong sandbox cô lập. Plugin không được truy cập trực tiếp vào sandbox.',
    },
    plugin_read: {
      label: 'Đọc plugin',
      description: 'Liệt kê plugin và lệnh đã cài',
    },
  },
};
