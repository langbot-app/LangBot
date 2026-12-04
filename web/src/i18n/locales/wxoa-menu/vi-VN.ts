export default {
  tab: 'Menu tùy chỉnh',
  title: 'Menu tùy chỉnh của Official Account',
  description:
    'Chỉnh sửa các nút ở cuối khung chat của Official Account. Sau khi tài khoản được kết nối với LangBot, WeChat sẽ vô hiệu hóa menu chỉnh sửa trong bảng điều khiển web của nó, vì vậy hãy xuất bản menu từ đây.',
  status: {
    published: 'Đã xuất bản',
    outOfSync: 'Thay đổi chưa đồng bộ',
    unpublished: 'Chưa đồng bộ lên WeChat',
    unknown: 'Không rõ trạng thái xuất bản',
  },
  actions: {
    import: 'Nhập từ WeChat',
    importing: 'Đang nhập…',
    save: 'Lưu',
    saving: 'Đang lưu…',
    more: 'Thao tác khác',
    deleteRemote: 'Xóa menu trên WeChat',
    refresh: 'Làm mới trạng thái đồng bộ',
    addTop: 'Thêm menu',
    addSub: 'Thêm nút con',
    saveAndSync: 'Lưu và đồng bộ lên WeChat',
    addTopFull: 'Thêm menu cấp cao nhất',
    deleteTop: 'Xóa menu này',
    deleteSub: 'Xóa nút con này',
    moveUp: 'Di chuyển lên',
    moveDown: 'Di chuyển xuống',
  },
  unsaved: 'Có thay đổi chưa lưu',
  botDisabled:
    'Bot đang bị tắt. Hãy bật bot để nhập, đồng bộ hoặc xóa menu trên WeChat; bạn vẫn có thể chỉnh sửa và lưu tại đây.',
  validationSummary:
    'Còn {{count}} nút cần xử lý trước khi menu có thể đồng bộ lên WeChat.',
  structure: {
    title: 'Cấu trúc menu',
    hint: 'Nhấp vào một nút để chỉnh sửa; dùng các mũi tên để sắp xếp lại.',
    needsFix: 'Cần xử lý',
    subFull: 'Đã đủ nút con (tối đa {{max}})',
    topFull: 'Đã đủ menu cấp cao nhất (tối đa {{max}})',
  },
  empty: {
    title: 'Chưa có menu',
    description:
      'Nhập menu bạn đã có trên WeChat, hoặc bắt đầu từ đầu. Tối đa 3 nút cấp cao nhất, mỗi nút có tối đa 5 nút con.',
  },
  preview: {
    title: 'Xem trước',
    hint: 'Nhấp vào một nút trong phần xem trước để xem người dùng nhận được gì.',
    welcome: 'Xin chào, tôi có thể giúp gì cho bạn?',
    clickedReply: '(Nhấn "{{name}}" sẽ tự động trả lời)',
    clickedAi: '(Nhấn "{{name}}" sẽ gửi tin nhắn này thay cho người dùng)',
    aiReply: 'AI trả lời tin nhắn này bằng cấu hình chat của bạn.',
    opensUrl: 'Mở trang web: {{url}}',
    opensMiniprogram: 'Mở mini program: {{appid}}',
    eventSent:
      'Gửi sự kiện {{key}}, được xử lý bởi bộ xử lý gắn trong định tuyến sự kiện.',
    empty: '(trống)',
  },
  editor: {
    title: 'Cài đặt nút',
    noSelection:
      'Hãy chọn một nút trong Cấu trúc menu hoặc trong phần xem trước để chỉnh sửa.',
    name: 'Tên nút',
    nameBytes: '{{used}}/{{max}} byte (một chữ Hán khoảng 3 byte)',
    type: 'Khi nhấn',
    topLevel: 'Menu cấp cao nhất',
    subLevel: 'Nút con',
    defaultTopName: 'Menu {{n}}',
    defaultSubName: 'Mục {{n}}',
    subButtons: 'Nút con ({{count}}/{{max}})',
    groupHint:
      'Nhấn vào menu cấp cao nhất sẽ mở các nút con của nó và tự nó không kích hoạt gì. Thêm, sắp xếp lại và xóa nút con trong Cấu trúc menu.',
  },
  types: {
    group: {
      label: 'Mở nút con',
      description: 'Gộp nhiều nút vào một menu',
    },
    view: { label: 'Mở trang web', description: 'Đi tới một URL' },
    miniprogram: {
      label: 'Mở mini program',
      description: 'Mở một trang của mini program đã liên kết',
    },
    reply: {
      label: 'Trả lời bằng văn bản cố định',
      description: 'Trả lời bằng văn bản đặt sẵn, không gọi AI',
    },
    ai: {
      label: 'Để AI trả lời',
      description: 'Gửi tin nhắn thay cho người dùng và AI sẽ trả lời',
    },
    event: {
      label: 'Kích hoạt sự kiện (nâng cao)',
      description: 'Được Agent hoặc plugin xử lý thông qua định tuyến sự kiện',
    },
    unsupported: {
      label: 'Loại không được hỗ trợ',
      description:
        'Các nút tin tức, hình ảnh và tài liệu khác từ bảng điều khiển WeChat; hãy chuyển sang loại khác',
    },
  },
  fields: {
    url: 'URL',
    urlPlaceholder: 'https://example.com',
    appid: 'AppID của mini program',
    appidPlaceholder: 'wx1234567890abcdef',
    pagepath: 'Đường dẫn trang của mini program',
    pagepathPlaceholder: 'pages/index/index',
    fallbackUrl: 'Trang web dự phòng',
    fallbackUrlHint:
      'Các ứng dụng WeChat đời cũ không mở được mini program sẽ mở URL này.',
    replyText: 'Nội dung trả lời',
    replyTextPlaceholder:
      'vd. Chúng tôi làm việc từ thứ Hai đến thứ Sáu, 9:00-18:00',
    replyTextHint:
      'Người dùng nhận được văn bản này ngay sau khi nhấn, không tốn tín dụng AI.',
    aiText: 'Tin nhắn gửi đến AI',
    aiTextPlaceholder: 'vd. Hãy giới thiệu về sản phẩm của bạn',
    aiTextHint:
      'LangBot coi đây là tin nhắn từ người dùng và để pipeline chat hoặc Agent hiện tại trả lời.',
    eventKey: 'Khóa sự kiện',
    eventKeyPlaceholder: 'ORDER_QUERY',
    eventKeyHint:
      'Khi nhấn sẽ phát ra sự kiện platform.specific (officialaccount.CLICK) có EventKey là giá trị này. Hãy thêm một liên kết trong Cấu hình → Định tuyến sự kiện và lọc theo EventKey để chuyển cho Agent.',
    copyFilter: 'Sao chép bộ lọc',
    filterCopied: 'Đã sao chép bộ lọc',
  },
  errors: {
    nameRequired: 'Hãy nhập tên nút',
    nameTooLong: 'Tên quá dài',
    urlInvalid: 'URL phải bắt đầu bằng http:// hoặc https://',
    urlTooLong: 'URL không được vượt quá 1024 byte',
    appidRequired: 'Hãy nhập AppID của mini program',
    pagepathRequired: 'Hãy nhập đường dẫn trang của mini program',
    textRequired: 'Hãy nhập văn bản',
    textTooLong: 'Văn bản không được vượt quá 2000 ký tự',
    keyRequired: 'Hãy nhập khóa sự kiện',
    keyReserved: 'Khóa sự kiện không được bắt đầu bằng lb:',
    keyTooLong: 'Khóa sự kiện không được vượt quá 128 byte',
    groupEmpty: 'Hãy thêm ít nhất một nút con',
    unsupported: 'Hãy chuyển sang loại nút được hỗ trợ',
  },
  importConfirm: {
    title: 'Thay menu hiện tại bằng menu từ WeChat?',
    confirm: 'Nhập',
    description:
      'Đọc menu hiện có trên Official Account (kể cả menu chỉnh sửa trong bảng điều khiển web và bị WeChat vô hiệu hóa) và lưu vào LangBot, thay thế menu ở đây. Menu chỉ đến WeChat sau khi bạn nhấp Lưu và đồng bộ lên WeChat.',
  },
  deleteConfirm: {
    title: 'Xóa menu trên WeChat?',
    description:
      'Khung chat Official Account sẽ không còn hiển thị menu. Menu đã lưu trong LangBot được giữ lại và có thể xuất bản lại.',
    confirm: 'Xóa',
  },
  toasts: {
    saved: 'Đã lưu menu',
    imported:
      'Đã nhập và lưu vào LangBot. Hãy xem lại, rồi nhấp Lưu và đồng bộ lên WeChat.',
    importedEmpty: 'Hiện tài khoản chưa có menu',
    importWarnings: 'Có {{count}} nút cần thay đổi',
    deleted: 'Đã xóa menu trên WeChat',
    saveFailed: 'Không thể lưu menu',
    importFailed: 'Nhập thất bại',
    deleteFailed: 'Xóa thất bại',
    savedBotDisabled: 'Đã lưu. Hãy bật bot và lưu lại để đồng bộ lên WeChat.',
    savedNotSynced: 'Đã lưu vào LangBot, nhưng chưa thể đồng bộ lên WeChat',
    synced: 'Đã lưu và đồng bộ lên WeChat',
    syncFailed: 'Đã lưu vào LangBot, nhưng đồng bộ lên WeChat thất bại',
  },
  wechatErrors: {
    credentials: 'AppID hoặc AppSecret sai. Hãy kiểm tra cấu hình bot.',
    ipWhitelist:
      'IP đi ra của máy chủ LangBot không nằm trong danh sách trắng IP của tài khoản. Hãy sao chép các địa chỉ trong "IP Whitelist" ở tab Cấu hình rồi thêm vào danh sách trắng IP API trên nền tảng nhà phát triển WeChat.',
    unauthorized:
      'Tài khoản này không có quyền dùng API menu tùy chỉnh. Tài khoản đăng ký chưa xác minh thường không có; tài khoản dịch vụ và tài khoản đăng ký đã xác minh thì có.',
    url: 'Có URL không hợp lệ. Hãy kiểm tra các URL trong nút của bạn.',
    buttonCount: 'Số lượng nút vượt quá giới hạn của WeChat.',
    buttonName: 'Có tên nút quá dài.',
    buttonKey: 'Có khóa sự kiện không đáp ứng giới hạn của WeChat.',
    miniprogram:
      'Mini program chưa được liên kết với tài khoản này. Hãy liên kết trong bảng điều khiển WeChat trước.',
    noMenu: 'Tài khoản chưa có menu nào được xuất bản qua API.',
    generic: 'WeChat trả về lỗi {{errcode}}: {{errmsg}}',
  },
};
