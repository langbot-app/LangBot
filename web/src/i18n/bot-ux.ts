export const botUx = {
  'zh-Hans': {
    platform: '机器人要用在哪个平台？',
    search: '搜索平台',
    scenarioTitle: '第一次创建机器人？',
    scenarioBody: '选一个用途，按提示接入平台、设置回复并试聊。',
    scenario: '按场景创建',
    createDraft: '创建草稿',
    draft: '完成平台设置并启用后，机器人才会接收消息。',
    connect: '按平台要求完成设置，再启用机器人。',
    test: '在 {{platform}} 发一条测试消息，到「{{sessions}}」查看收发记录。',
    help: '问助手怎么接入',
    troubleshoot: '没有回复？问助手',
    setupRequest:
      '请一步步指导我接入 {{platform}}，告诉我需要在哪些页面操作。不要索取密钥，也不要替我更改设置。',
    checkRequest:
      '请检查这个 {{platform}} 机器人没有回复的原因。先确认是否收到消息，再检查回复规则、运行器和模型。只做诊断，给出下一步建议。',
    runner: '聊天「{{name}}」还没有运行器，暂时无法回复。',
    chooseRunner: '选择运行器',
  },
  'zh-Hant': {
    platform: '機器人要用在哪個平台？',
    search: '搜尋平台',
    scenarioTitle: '第一次建立機器人？',
    scenarioBody: '選擇用途，按照指示連接平台、設定回覆並試聊。',
    scenario: '依情境建立',
    createDraft: '建立草稿',
    draft: '完成平台設定並啟用後，機器人才會接收訊息。',
    connect: '按照平台要求完成設定，再啟用機器人。',
    test: '在 {{platform}} 傳送一則測試訊息，到「{{sessions}}」查看收發紀錄。',
    help: '詢問助手如何連接',
    troubleshoot: '沒有回覆？詢問助手',
    setupRequest:
      '請逐步指導我連接 {{platform}}，告訴我需要在哪些頁面操作。請勿索取密鑰或代為修改設定。',
    checkRequest:
      '請檢查這個 {{platform}} 機器人沒有回覆的原因。先確認是否收到訊息，再檢查回覆規則、執行器和模型。只做診斷並建議下一步。',
    runner: '聊天「{{name}}」還沒有執行器，暫時無法回覆。',
    chooseRunner: '選擇執行器',
  },
  'en-US': {
    platform: 'Where will your bot run?',
    search: 'Search platforms',
    scenarioTitle: 'Creating your first bot?',
    scenarioBody:
      'Pick a use case for help connecting a platform, setting up replies and testing your bot.',
    scenario: 'Start with a scenario',
    createDraft: 'Create draft',
    draft:
      'Your bot can receive messages once you connect the platform and enable it.',
    connect: 'Complete the platform settings, then enable the bot.',
    test: 'Send a test message on {{platform}}. Check {{sessions}} for incoming messages and replies.',
    help: 'Ask for setup help',
    troubleshoot: 'No reply? Ask the assistant',
    setupRequest:
      'Walk me through connecting {{platform}}. Tell me which pages to open. Do not ask for secrets or make any changes.',
    checkRequest:
      'Help me diagnose why this {{platform}} bot does not reply. Check whether messages arrive, then check the reply rules, runner and model. Suggest the next step without making changes.',
    runner: 'The chat “{{name}}” needs a runner before it can reply.',
    chooseRunner: 'Choose a runner',
  },
  'ja-JP': {
    platform: 'どのプラットフォームで使いますか？',
    search: 'プラットフォームを検索',
    scenarioTitle: '初めてボットを作成しますか？',
    scenarioBody:
      '用途を選び、案内に沿って接続、返信の設定、テストを進められます。',
    scenario: 'シナリオから作成',
    createDraft: '下書きを作成',
    draft: '接続設定を終えてボットを有効にすると、メッセージを受信できます。',
    connect: 'プラットフォームの設定を済ませて、ボットを有効にしてください。',
    test: '{{platform}} でテストメッセージを送り、{{sessions}}で受信と返信を確認してください。',
    help: '接続方法をアシスタントに聞く',
    troubleshoot: '返信がない場合に相談',
    setupRequest:
      '{{platform}} に接続する手順と開くページを順に教えてください。秘密情報の要求や設定の変更はしないでください。',
    checkRequest:
      'この {{platform}} ボットが返信しない原因を調べてください。メッセージの受信、返信ルール、ランナー、モデルの順に確認し、設定は変えずに次の手順を提案してください。',
    runner: 'チャット「{{name}}」が返信するにはランナーが必要です。',
    chooseRunner: 'ランナーを選ぶ',
  },
  'ko-KR': {
    platform: '어떤 플랫폼에서 봇을 사용하시나요?',
    search: '플랫폼 검색',
    scenarioTitle: '봇을 처음 만드시나요?',
    scenarioBody:
      '용도를 선택하고 안내에 따라 플랫폼을 연결한 다음 응답을 설정하고 테스트하세요.',
    scenario: '시나리오로 만들기',
    createDraft: '초안 만들기',
    draft: '플랫폼 연결 후 봇을 활성화해야 메시지를 받을 수 있습니다.',
    connect: '플랫폼 설정을 마친 다음 봇을 활성화하세요.',
    test: '{{platform}}에서 테스트 메시지를 보낸 후 {{sessions}}에서 수신 및 응답 기록을 확인하세요.',
    help: '연결 방법 물어보기',
    troubleshoot: '응답이 없나요? 도우미에게 질문하기',
    setupRequest:
      '{{platform}} 연결 방법을 열어야 할 페이지와 함께 단계별로 알려 주세요. 비밀 정보를 요청하거나 설정을 바꾸지 마세요.',
    checkRequest:
      '이 {{platform}} 봇의 응답이 없는 원인을 찾아주세요. 메시지 수신, 응답 규칙, 러너, 모델을 차례로 확인하고 설정 변경 없이 다음 단계를 제안하세요.',
    runner: '채팅 “{{name}}”이 응답하려면 러너가 필요합니다.',
    chooseRunner: '러너 선택',
  },
  'es-ES': {
    platform: '¿En qué plataforma usarás el bot?',
    search: 'Buscar plataformas',
    scenarioTitle: '¿Es tu primer bot?',
    scenarioBody:
      'Elige un caso de uso para conectar la plataforma, configurar las respuestas y hacer una prueba paso a paso.',
    scenario: 'Empezar con un escenario',
    createDraft: 'Crear borrador',
    draft:
      'El bot podrá recibir mensajes cuando conectes la plataforma y lo actives.',
    connect: 'Completa la configuración de la plataforma y activa el bot.',
    test: 'Envía un mensaje de prueba en {{platform}} y revisa los mensajes y las respuestas en {{sessions}}.',
    help: 'Pedir ayuda para conectar',
    troubleshoot: '¿Sin respuesta? Consultar al asistente',
    setupRequest:
      'Guíame paso a paso para conectar {{platform}}. Indica qué páginas abrir. No solicites claves ni cambies la configuración.',
    checkRequest:
      'Diagnostica por qué este bot de {{platform}} no responde. Revisa la recepción de mensajes, las reglas de respuesta, el ejecutor y el modelo. Sugiere el siguiente paso sin hacer cambios.',
    runner: 'El chat «{{name}}» necesita un ejecutor para responder.',
    chooseRunner: 'Elegir ejecutor',
  },
  'pt-BR': {
    platform: 'Em qual plataforma você usará o bot?',
    search: 'Buscar plataformas',
    scenarioTitle: 'É seu primeiro bot?',
    scenarioBody:
      'Escolha um caso de uso para conectar a plataforma, configurar as respostas e testar o bot com orientação.',
    scenario: 'Começar com um cenário',
    createDraft: 'Criar rascunho',
    draft:
      'O bot poderá receber mensagens depois de conectar a plataforma e ativá-lo.',
    connect: 'Conclua as configurações da plataforma e ative o bot.',
    test: 'Envie uma mensagem de teste em {{platform}} e veja o histórico de mensagens e respostas em {{sessions}}.',
    help: 'Pedir ajuda para conectar',
    troubleshoot: 'Sem resposta? Pergunte ao assistente',
    setupRequest:
      'Explique passo a passo como conectar {{platform}} e quais páginas abrir. Não solicite chaves nem altere as configurações.',
    checkRequest:
      'Verifique por que este bot de {{platform}} não responde. Confira a chegada das mensagens, as regras de resposta, o executor e o modelo. Sugira o próximo passo sem alterar nada.',
    runner: 'O chat “{{name}}” precisa de um executor para responder.',
    chooseRunner: 'Escolher executor',
  },
  'ru-RU': {
    platform: 'Где будет работать бот?',
    search: 'Поиск платформы',
    scenarioTitle: 'Создаёте первого бота?',
    scenarioBody:
      'Выберите задачу и следуйте подсказкам, чтобы подключить платформу, настроить ответы и протестировать бота.',
    scenario: 'Начать со сценария',
    createDraft: 'Создать черновик',
    draft: 'Чтобы получать сообщения, подключите платформу и включите бота.',
    connect: 'Завершите настройку платформы и включите бота.',
    test: 'Отправьте тестовое сообщение в {{platform}}. Проверьте сообщения и ответы в разделе «{{sessions}}».',
    help: 'Спросить о подключении',
    troubleshoot: 'Нет ответа? Спросите помощника',
    setupRequest:
      'Объясни по шагам, как подключить {{platform}} и какие страницы открыть. Не запрашивай ключи и не меняй настройки.',
    checkRequest:
      'Выясни, почему этот бот в {{platform}} не отвечает. Проверь получение сообщений, правила ответа, исполнитель и модель. Предложи следующий шаг, не меняя настройки.',
    runner: 'Чтобы чат «{{name}}» мог отвечать, нужен исполнитель.',
    chooseRunner: 'Выбрать исполнитель',
  },
  'vi-VN': {
    platform: 'Bạn muốn dùng bot trên nền tảng nào?',
    search: 'Tìm nền tảng',
    scenarioTitle: 'Lần đầu tạo bot?',
    scenarioBody:
      'Chọn mục đích sử dụng để được hướng dẫn kết nối nền tảng, cấu hình trả lời và thử trò chuyện.',
    scenario: 'Bắt đầu với một kịch bản',
    createDraft: 'Tạo bản nháp',
    draft: 'Bot có thể nhận tin sau khi bạn kết nối nền tảng và bật bot.',
    connect: 'Hoàn tất thiết lập nền tảng rồi bật bot.',
    test: 'Gửi tin nhắn thử trên {{platform}}. Xem tin nhắn và câu trả lời trong mục {{sessions}}.',
    help: 'Hỏi cách kết nối',
    troubleshoot: 'Không có trả lời? Hỏi trợ lý',
    setupRequest:
      'Hướng dẫn tôi từng bước kết nối {{platform}} và chỉ rõ các trang cần mở. Không yêu cầu khóa bí mật hoặc thay đổi cài đặt.',
    checkRequest:
      'Tìm nguyên nhân bot {{platform}} này không trả lời. Kiểm tra tin nhắn đến, quy tắc trả lời, trình chạy và mô hình. Đề xuất bước tiếp theo và không thay đổi cài đặt.',
    runner: 'Cuộc trò chuyện “{{name}}” cần có trình chạy để trả lời.',
    chooseRunner: 'Chọn trình chạy',
  },
  'th-TH': {
    platform: 'จะใช้บอตบนแพลตฟอร์มใด',
    search: 'ค้นหาแพลตฟอร์ม',
    scenarioTitle: 'สร้างบอตครั้งแรกใช่ไหม',
    scenarioBody:
      'เลือกกรณีใช้งานเพื่อดูวิธีเชื่อมต่อแพลตฟอร์ม ตั้งค่าการตอบ และทดสอบบอตทีละขั้นตอน',
    scenario: 'เริ่มจากสถานการณ์',
    createDraft: 'สร้างฉบับร่าง',
    draft: 'บอตจะรับข้อความได้เมื่อคุณเชื่อมต่อแพลตฟอร์มและเปิดใช้งานบอต',
    connect: 'ตั้งค่าแพลตฟอร์มให้เสร็จแล้วเปิดใช้งานบอต',
    test: 'ส่งข้อความทดสอบบน {{platform}} แล้วตรวจสอบข้อความและคำตอบใน{{sessions}}',
    help: 'ถามวิธีเชื่อมต่อ',
    troubleshoot: 'บอตไม่ตอบใช่ไหม ถามผู้ช่วย',
    setupRequest:
      'ช่วยแนะนำขั้นตอนเชื่อมต่อ {{platform}} พร้อมหน้าที่ต้องเปิดทีละขั้น อย่าขอข้อมูลลับหรือเปลี่ยนการตั้งค่า',
    checkRequest:
      'ช่วยตรวจสอบสาเหตุที่บอต {{platform}} นี้ไม่ตอบ โดยตรวจสอบการรับข้อความ กฎการตอบ ตัวรัน และโมเดล แล้วแนะนำขั้นตอนต่อไปโดยไม่เปลี่ยนการตั้งค่า',
    runner: 'แชต “{{name}}” ต้องมีตัวรันจึงจะตอบได้',
    chooseRunner: 'เลือกตัวรัน',
  },
};
