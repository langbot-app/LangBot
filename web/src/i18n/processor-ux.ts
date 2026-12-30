export const processorUx = {
  'zh-Hans': {
    createAgent: '创建 Agent',
    plan: '我在选机器人处理器，当前选中「{{kind}}」。先问我想在什么情况下做什么，再推荐最简单的处理方式和设置。先不要创建或修改资源。',
    purpose: '选择用途',
    question: '你希望机器人做什么？',
    pipeline: '用 AI 回复消息，适合日常对话和知识问答。',
    agent: '让 AI 响应事件，欢迎新成员或调用工具。',
    workflow: '按固定步骤处理任务，例如先分类，再分别回复。',
    plugin: '用插件自带的规则处理事件，无需 AI。',
    engine: 'AI 引擎',
    browseEngines: '浏览引擎市场',
    noEngine:
      '还没有可用的 AI 引擎。可以从市场安装，初次使用推荐「本地 Agent」（LocalAgent）。',
    pick: '在列表中选择已安装的组件，或安装一个新组件。',
    chatNext: '创建后，先检查模型并试聊，再把聊天关联到机器人。',
    agentNext: '创建后，写下处理要求，再用示例事件测试 Agent。',
    pluginNext: '创建后，检查插件设置并测试，再关联到机器人。',
    workflowNext: '创建后，可以从模板开始，或在空白画布上添加步骤。',
    bindNext: '创建后会选中这个处理器。保存机器人即可应用。',
    noAccess: '需要资源管理权限才能创建处理器。',
  },
  'en-US': {
    createAgent: 'Create an Agent',
    plan: 'I am choosing a bot processor and have selected {{kind}}. Ask me what should happen and when. Then suggest the simplest type and settings. Do not create or change anything yet.',
    purpose: 'Purpose',
    question: 'What should your bot do?',
    pipeline: 'Use AI to chat and answer questions from a knowledge base.',
    agent: 'Let AI decide how to handle events, welcome members or use tools.',
    workflow: 'Follow fixed steps, such as sorting requests before replying.',
    plugin: 'Handle events with rules from a plugin. No AI required.',
    engine: 'AI engine',
    browseEngines: 'Browse engines',
    noEngine:
      'No AI engine is available. Open the marketplace to install one. Local Agent (LocalAgent) is a good starting point.',
    pick: 'Choose an installed component from the list or install a new one.',
    chatNext:
      'After creation, check the model and try a chat before connecting a bot.',
    agentNext:
      'Next, give the Agent instructions and test it with a sample event.',
    pluginNext:
      'Next, check the plugin settings and run a test before connecting a bot.',
    workflowNext: 'Next, choose a template or add steps to a blank canvas.',
    bindNext:
      'The new processor will be selected here. Save the bot to apply it.',
    noAccess: 'You need permission to manage resources to create processors.',
  },
  'zh-Hant': {
    createAgent: '建立 Agent',
    plan: '我正在選擇機器人處理器，目前選了「{{kind}}」。先問我想在什麼情況下做什麼，再推薦最簡單的處理方式和設定。先不要建立或修改資源。',
    purpose: '選擇用途',
    question: '你希望機器人做什麼？',
    pipeline: '使用 AI 回覆訊息，適合日常對話和知識問答。',
    agent: '讓 AI 回應事件，歡迎新成員或呼叫工具。',
    workflow: '依固定步驟處理任務，例如先分類，再分別回覆。',
    plugin: '使用外掛提供的規則處理事件，無需 AI。',
    engine: 'AI 引擎',
    browseEngines: '瀏覽引擎市集',
    noEngine:
      '目前沒有可用的 AI 引擎。可以從市集安裝，初次使用建議選擇「本機 Agent」（LocalAgent）。',
    pick: '從清單選擇已安裝的元件，或安裝新元件。',
    chatNext: '建立後，先檢查模型並試聊，再將聊天連結到機器人。',
    agentNext: '建立後，寫下處理要求，再用範例事件測試 Agent。',
    pluginNext: '建立後，檢查外掛設定並測試，再連結到機器人。',
    workflowNext: '建立後，可以從範本開始，或在空白畫布上新增步驟。',
    bindNext: '建立後會選取這個處理器。儲存機器人即可套用。',
    noAccess: '需要資源管理權限才能建立處理器。',
  },
  'ja-JP': {
    createAgent: 'Agent を作成',
    plan: 'ボットのプロセッサーを選んでいます。現在の選択は「{{kind}}」です。いつ何をしたいか聞いてから、最も簡単な種類と設定を提案してください。まだ作成や変更はしないでください。',
    purpose: '用途',
    question: 'ボットに何をさせたいですか？',
    pipeline: 'AI が会話したり、ナレッジベースを使って質問に答えたりします。',
    agent:
      '新しいメンバーの歓迎やツールの利用など、イベントへの対応を AI が判断します。',
    workflow: '問い合わせを分類して返信するなど、決まった手順を実行します。',
    plugin: 'AI を使わずにプラグインのルールでイベントを処理します。',
    engine: 'AI ランナー',
    browseEngines: 'マーケットで探す',
    noEngine:
      '使用できる AI エンジンがありません。マーケットからインストールしてください。初めての方には LocalAgent がおすすめです。',
    pick: 'インストール済みのコンポーネントを選ぶか、新しくインストールしてください。',
    chatNext:
      '作成後、モデルを確認してチャットを試してからボットに接続します。',
    agentNext: '作成後、指示を書いてサンプルイベントで Agent をテストします。',
    pluginNext:
      '作成後、プラグインの設定を確認し、テストしてからボットに接続します。',
    workflowNext:
      '作成後、テンプレートを選ぶか、空のキャンバスにステップを追加します。',
    bindNext:
      '作成したプロセッサーが選択されます。ボットを保存して適用します。',
    noAccess: 'プロセッサーの作成にはリソースの管理権限が必要です。',
  },
  'ko-KR': {
    createAgent: '에이전트 만들기',
    plan: '봇 처리기를 고르고 있고 현재 선택은 {{kind}}입니다. 언제 무엇을 원하는지 물어본 후 가장 간단한 유형과 설정을 추천해 주세요. 아직 만들거나 수정하지 마세요.',
    purpose: '용도 선택',
    question: '봇이 어떤 일을 하면 좋을까요?',
    pipeline: 'AI로 대화하고 지식 베이스를 바탕으로 질문에 답합니다.',
    agent: '새 멤버 환영이나 도구 사용 등 이벤트 처리 방법을 AI가 판단합니다.',
    workflow: '요청을 분류한 뒤 답하는 등 정해진 단계를 따릅니다.',
    plugin: 'AI 없이 플러그인의 규칙으로 이벤트를 처리합니다.',
    engine: 'AI 실행기',
    browseEngines: '마켓에서 찾기',
    noEngine:
      '사용 가능한 AI 엔진이 없습니다. 마켓에서 설치하세요. 처음이라면 LocalAgent를 추천합니다.',
    pick: '목록에서 설치된 구성 요소를 선택하거나 새로 설치하세요.',
    chatNext: '생성 후 모델을 확인하고 대화를 테스트한 뒤 봇에 연결하세요.',
    agentNext: '생성 후 지침을 작성하고 예시 이벤트로 Agent를 테스트하세요.',
    pluginNext: '생성 후 플러그인 설정을 확인하고 테스트한 뒤 봇에 연결하세요.',
    workflowNext: '생성 후 템플릿을 선택하거나 빈 캔버스에 단계를 추가하세요.',
    bindNext: '생성한 처리기가 선택됩니다. 봇을 저장하여 적용하세요.',
    noAccess: '처리기를 생성하려면 리소스 관리 권한이 필요합니다.',
  },
  'es-ES': {
    createAgent: 'Crear un agente',
    plan: 'Estoy eligiendo un procesador para el bot. Seleccioné {{kind}}. Pregúntame qué quiero hacer y cuándo. Después sugiere el tipo y los ajustes más sencillos. Aún no crees ni cambies nada.',
    purpose: 'Objetivo',
    question: '¿Qué quieres que haga tu bot?',
    pipeline:
      'Conversar con IA y responder preguntas usando una base de conocimientos.',
    agent:
      'Dejar que la IA decida cómo responder a eventos, dar la bienvenida o usar herramientas.',
    workflow:
      'Seguir pasos fijos, como clasificar solicitudes antes de responder.',
    plugin: 'Gestionar eventos con las reglas de un complemento, sin IA.',
    engine: 'Motor de IA',
    browseEngines: 'Explorar motores',
    noEngine:
      'No hay motores de IA disponibles. Instala uno desde el mercado. Para empezar, recomendamos LocalAgent.',
    pick: 'Elige un componente instalado de la lista o instala uno nuevo.',
    chatNext:
      'Después, revisa el modelo y prueba el chat antes de conectar un bot.',
    agentNext:
      'Después, escribe las instrucciones y prueba el agente con un evento de ejemplo.',
    pluginNext:
      'Después, revisa los ajustes del complemento y pruébalo antes de conectar un bot.',
    workflowNext:
      'Después, elige una plantilla o añade pasos a un lienzo vacío.',
    bindNext:
      'El nuevo procesador quedará seleccionado. Guarda el bot para aplicar el cambio.',
    noAccess: 'Necesitas permiso para gestionar recursos y crear procesadores.',
  },
  'pt-BR': {
    createAgent: 'Criar agente',
    plan: 'Estou escolhendo um processador para o bot e selecionei {{kind}}. Pergunte o que quero fazer e quando. Sugira o tipo e a configuração mais simples. Não crie nem altere nada ainda.',
    purpose: 'Objetivo',
    question: 'O que você quer que o bot faça?',
    pipeline:
      'Usar IA para conversar e responder perguntas com uma base de conhecimento.',
    agent:
      'Deixar a IA decidir como lidar com eventos, dar boas-vindas ou usar ferramentas.',
    workflow:
      'Seguir etapas fixas, como classificar solicitações antes de responder.',
    plugin: 'Tratar eventos com as regras de um plugin, sem usar IA.',
    engine: 'Executor de IA',
    browseEngines: 'Explorar motores',
    noEngine:
      'Nenhum motor de IA disponível. Instale um no marketplace. Recomendamos o LocalAgent para começar.',
    pick: 'Selecione um componente instalado na lista ou instale um novo.',
    chatNext:
      'Depois, confira o modelo e teste o chat antes de conectar um bot.',
    agentNext:
      'Depois, escreva as instruções e teste o agente com um evento de exemplo.',
    pluginNext:
      'Depois, confira as configurações do plugin e teste antes de conectar um bot.',
    workflowNext:
      'Depois, escolha um modelo ou adicione etapas à tela em branco.',
    bindNext:
      'O novo processador será selecionado. Salve o bot para aplicar a mudança.',
    noAccess:
      'É preciso ter permissão para gerenciar recursos para criar processadores.',
  },
  'ru-RU': {
    createAgent: 'Создать агента',
    plan: 'Я выбираю обработчик для бота. Сейчас выбран вариант «{{kind}}». Спроси, что и когда нужно сделать, затем предложи самый простой тип и настройки. Пока ничего не создавай и не меняй.',
    purpose: 'Назначение',
    question: 'Что должен делать бот?',
    pipeline: 'Вести диалог с помощью ИИ и отвечать на вопросы по базе знаний.',
    agent:
      'Поручить ИИ выбирать действия при событиях, приветствовать новичков и использовать инструменты.',
    workflow:
      'Выполнять заданные шаги, например сортировать запросы перед ответом.',
    plugin: 'Обрабатывать события по правилам плагина без ИИ.',
    engine: 'Исполнитель ИИ',
    browseEngines: 'Открыть каталог',
    noEngine:
      'Нет доступных ИИ-движков. Установите один из каталога. Для начала рекомендуем LocalAgent.',
    pick: 'Выберите установленный компонент из списка или установите новый.',
    chatNext:
      'После создания проверьте модель и протестируйте чат перед подключением бота.',
    agentNext:
      'Затем напишите инструкции и протестируйте агента на примере события.',
    pluginNext:
      'Затем проверьте настройки плагина и протестируйте его перед подключением бота.',
    workflowNext: 'Затем выберите шаблон или добавьте шаги на пустой холст.',
    bindNext:
      'Новый обработчик будет выбран. Сохраните бота, чтобы применить изменения.',
    noAccess: 'Для создания обработчиков нужно право на управление ресурсами.',
  },
  'th-TH': {
    createAgent: 'สร้างเอเจนต์',
    plan: 'ฉันกำลังเลือกตัวประมวลผลสำหรับบอต ตอนนี้เลือก {{kind}} ช่วยถามว่าฉันต้องการทำอะไรและเมื่อไร แล้วแนะนำประเภทและการตั้งค่าที่ง่ายที่สุด อย่าเพิ่งสร้างหรือเปลี่ยนแปลงอะไร',
    purpose: 'วัตถุประสงค์',
    question: 'ต้องการให้บอตทำอะไร?',
    pipeline: 'ใช้ AI สนทนาและตอบคำถามจากฐานความรู้',
    agent:
      'ให้ AI ตัดสินใจว่าจะจัดการเหตุการณ์ ต้อนรับสมาชิก หรือใช้เครื่องมืออย่างไร',
    workflow: 'ทำตามขั้นตอนที่กำหนด เช่น จัดหมวดหมู่คำขอก่อนตอบ',
    plugin: 'จัดการเหตุการณ์ตามกฎของปลั๊กอินโดยไม่ต้องใช้ AI',
    engine: 'ตัวรัน AI',
    browseEngines: 'ดูเอนจินในตลาด',
    noEngine:
      'ยังไม่มีเอนจิน AI ที่ใช้ได้ ติดตั้งจากตลาดได้เลย แนะนำ LocalAgent สำหรับการเริ่มต้น',
    pick: 'เลือกส่วนประกอบที่ติดตั้งไว้จากรายการหรือติดตั้งใหม่',
    chatNext: 'หลังสร้าง ให้ตรวจสอบโมเดลและทดลองแชตก่อนเชื่อมต่อบอต',
    agentNext: 'หลังสร้าง ให้เขียนคำสั่งและทดสอบเอเจนต์ด้วยเหตุการณ์ตัวอย่าง',
    pluginNext:
      'หลังสร้าง ให้ตรวจสอบการตั้งค่าปลั๊กอินและทดสอบก่อนเชื่อมต่อบอต',
    workflowNext: 'หลังสร้าง ให้เลือกเทมเพลตหรือเพิ่มขั้นตอนลงบนพื้นที่ว่าง',
    bindNext: 'ระบบจะเลือกตัวประมวลผลใหม่ บันทึกบอตเพื่อใช้การเปลี่ยนแปลง',
    noAccess: 'ต้องมีสิทธิ์จัดการทรัพยากรจึงจะสร้างตัวประมวลผลได้',
  },
  'vi-VN': {
    createAgent: 'Tạo tác nhân',
    plan: 'Tôi đang chọn bộ xử lý cho bot và đã chọn {{kind}}. Hãy hỏi tôi cần làm gì và khi nào, sau đó đề xuất loại và cài đặt đơn giản nhất. Chưa tạo hay thay đổi gì cả.',
    purpose: 'Mục đích',
    question: 'Bạn muốn bot làm gì?',
    pipeline: 'Dùng AI trò chuyện và trả lời câu hỏi từ cơ sở kiến thức.',
    agent:
      'Để AI quyết định cách xử lý sự kiện, chào thành viên hoặc dùng công cụ.',
    workflow:
      'Làm theo các bước cố định, ví dụ phân loại yêu cầu trước khi trả lời.',
    plugin: 'Xử lý sự kiện theo quy tắc của plugin mà không cần AI.',
    engine: 'Trình chạy AI',
    browseEngines: 'Xem kho công cụ',
    noEngine:
      'Chưa có công cụ AI nào khả dụng. Hãy cài đặt từ kho tiện ích. Bạn có thể bắt đầu với LocalAgent.',
    pick: 'Chọn thành phần đã cài trong danh sách hoặc cài thành phần mới.',
    chatNext:
      'Sau khi tạo, kiểm tra mô hình và thử trò chuyện trước khi kết nối bot.',
    agentNext:
      'Sau khi tạo, nhập hướng dẫn và thử tác nhân với một sự kiện mẫu.',
    pluginNext:
      'Sau khi tạo, kiểm tra cài đặt plugin và chạy thử trước khi kết nối bot.',
    workflowNext:
      'Sau khi tạo, chọn mẫu hoặc thêm các bước trên khung vẽ trống.',
    bindNext: 'Bộ xử lý mới sẽ được chọn. Lưu bot để áp dụng thay đổi.',
    noAccess: 'Bạn cần quyền quản lý tài nguyên để tạo bộ xử lý.',
  },
};
