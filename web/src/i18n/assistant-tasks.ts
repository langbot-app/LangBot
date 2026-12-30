export const assistantTasks = {
  'zh-Hans': {
    build: '让助手搭建',
    plan: '帮我规划',
    configure: '帮我配置',
    replies: '帮我设置回复',
    diagnose: '帮我排查',
    review: '分析这些数据',
    buildRequest:
      '先问清机器人的用途和目标平台。检查可用的模型和扩展，推荐最简单的方案。确认后帮我创建未启用的机器人并配置回复，留给我试聊和上线。',
    planRequest: '先问我希望达成什么，再根据工作区现状推荐最少的配置步骤。',
    knowledgeRequest:
      '先问我要导入什么资料、解决什么问题。检查可用的知识引擎和模型，推荐合适的配置。',
    extensionRequest:
      '先了解我的需求，检查已有扩展，再推荐必要的扩展并说明权限和费用。',
    configureRequest:
      '先问我想改变什么，检查现有设置，给出最小改动并在确认后帮我配置。',
    repliesRequest:
      '检查这个机器人的回复规则、模型和知识库。先问我理想的回复效果，再提出调整方案，指出是否影响其他机器人。确认后帮我设置并提供试聊示例。',
    diagnoseRequest:
      '请只读排查这次失败，区分已确认的原因和推测，给出下一步以及如何验证。不要修改设置或索取密钥。',
    reviewRequest:
      '请只分析下列范围内的运行数据，指出异常和优先排查项。数据不足时说明缺少什么，不修改配置。',
    confirm:
      '修改前请列出改动前后和影响范围，等我确认。不要索取密钥或自动上线。',
  },
  'zh-Hant': {
    build: '請助手建立',
    plan: '幫我規劃',
    configure: '幫我設定',
    replies: '幫我設定回覆',
    diagnose: '幫我排查',
    review: '分析這些資料',
    buildRequest:
      '先問清楚機器人的用途和目標平台。檢查可用的模型與擴充功能，推薦最簡單的方案。確認後協助建立停用的機器人並設定回覆，讓我試聊和上線。',
    planRequest: '先問我希望達成什麼，再依工作區現況建議最少的設定步驟。',
    knowledgeRequest:
      '先問我要匯入什麼資料、解決什麼問題。檢查可用的知識引擎與模型，建議合適的設定。',
    extensionRequest:
      '先了解我的需求，檢查既有擴充功能，再推薦必要的項目並說明權限和費用。',
    configureRequest:
      '先問我想改變什麼，檢查目前設定，提出最小改動並在確認後協助設定。',
    repliesRequest:
      '檢查這個機器人的回覆規則、模型與知識庫。先問我理想的回覆效果，再提出調整方案，說明是否影響其他機器人。確認後協助設定並提供試聊範例。',
    diagnoseRequest:
      '請以唯讀方式排查這次失敗，區分已確認的原因和推測，提供下一步與驗證方式。不要更改設定或索取金鑰。',
    reviewRequest:
      '請只分析下列範圍的執行資料，指出異常與優先排查項目。資料不足時說明缺少什麼，不更改設定。',
    confirm:
      '修改前請列出變更前後與影響範圍，等我確認。不要索取金鑰或自動上線。',
  },
  'en-US': {
    build: 'Build with the assistant',
    plan: 'Help me plan',
    configure: 'Help me configure',
    replies: 'Set up replies with AI',
    diagnose: 'Help me troubleshoot',
    review: 'Analyze this data',
    buildRequest:
      'Ask what the bot should do and where it will run. Check available models and extensions and suggest the simplest setup. After approval, create a disabled bot with replies configured. Leave testing and activation to me.',
    planRequest:
      'Ask about my goal and suggest the fewest steps using what is already available in this workspace.',
    knowledgeRequest:
      'Ask what material I want to import and which questions it should answer. Check available knowledge engines and models and suggest a setup.',
    extensionRequest:
      'Ask what I need and check installed extensions. Recommend only what is missing and explain permissions and costs.',
    configureRequest:
      'Ask what I want to change, inspect the saved settings and propose the smallest change. Apply it after approval.',
    repliesRequest:
      'Check this bot’s reply rules, model and knowledge sources. Ask how replies should change. Explain which other bots would be affected. After approval, configure replies and suggest a test message.',
    diagnoseRequest:
      'Investigate this failure in read-only mode. Separate evidence from guesses, suggest a next step and explain how to verify it. Do not change settings or ask for secrets.',
    reviewRequest:
      'Analyze only the run data in the scope below. Highlight anomalies and what to investigate first. Say what data is missing and leave settings unchanged.',
    confirm:
      'Show the before and after values and who would be affected. Wait for my approval. Do not ask for secrets or go live automatically.',
  },
  'ja-JP': {
    build: 'アシスタントと作成',
    plan: '計画を相談',
    configure: '設定を依頼',
    replies: '返信設定を依頼',
    diagnose: '原因を調べる',
    review: 'データを分析',
    buildRequest:
      '目的と利用先を聞き、使えるモデルと拡張機能から最も簡単な構成を提案してください。承認後に無効状態でボットを作成し、返信を設定してください。テストと有効化は私が行います。',
    planRequest:
      '目的を聞き、今のワークスペースで必要な最小限の手順を提案してください。',
    knowledgeRequest:
      '取り込む資料と回答したい質問を聞き、使えるナレッジエンジンとモデルを調べて設定を提案してください。',
    extensionRequest:
      '要望と導入済みの拡張機能を確認し、不足分だけを権限と費用も含めて提案してください。',
    configureRequest:
      '希望を聞き、現在の設定を確認し、最小限の変更を提案して承認後に設定してください。',
    repliesRequest:
      'このボットの返信ルール、モデル、ナレッジを確認し、理想の返信を聞いてください。他のボットへの影響を示し、承認後に設定してテスト例を提案してください。',
    diagnoseRequest:
      '読み取り専用で失敗の原因を調べ、事実と推測を区別し、次の手順と検証方法を示してください。設定の変更や秘密鍵の要求はしないでください。',
    reviewRequest:
      '以下の範囲の実行データのみを分析し、異常と調査の優先順位、不足データを示してください。設定は変更しないでください。',
    confirm:
      '変更前後の値と影響範囲を示し、私の承認を待ってください。秘密鍵の要求や自動公開はしないでください。',
  },
  'ko-KR': {
    build: '도우미와 만들기',
    plan: '계획 도움받기',
    configure: '설정 도움받기',
    replies: '응답 설정 도움받기',
    diagnose: '원인 분석',
    review: '데이터 분석',
    buildRequest:
      '봇의 목적과 사용할 플랫폼을 물어보고 사용 가능한 모델과 확장 기능으로 가장 간단한 구성을 제안하세요. 승인 후 비활성 봇을 만들고 응답을 설정하세요. 테스트와 활성화는 제가 합니다.',
    planRequest:
      '목표를 물어보고 현재 작업 공간에서 가장 간단한 절차를 제안하세요.',
    knowledgeRequest:
      '가져올 자료와 답변할 질문을 물어보고 사용 가능한 지식 엔진과 모델로 설정을 제안하세요.',
    extensionRequest:
      '요구 사항과 설치된 확장 기능을 확인하고 추가로 필요한 기능의 권한과 비용을 알려 주세요.',
    configureRequest:
      '변경할 내용을 묻고 기존 설정을 확인한 뒤 최소 변경안을 제안하고 승인 후 적용하세요.',
    repliesRequest:
      '봇의 응답 규칙, 모델과 지식 기반을 확인하고 원하는 답변을 물어보세요. 다른 봇에 미치는 영향을 알리고 승인 후 설정과 테스트 예시를 제공하세요.',
    diagnoseRequest:
      '읽기 전용으로 실패 원인을 조사하고 사실과 추측을 구분해 다음 단계와 검증 방법을 알려 주세요. 설정을 변경하거나 키를 요청하지 마세요.',
    reviewRequest:
      '아래 범위의 실행 데이터만 분석하고 이상 징후와 조사 순서, 부족한 데이터를 알려 주세요. 설정은 변경하지 마세요.',
    confirm:
      '변경 전후 값과 영향 범위를 보여 주고 승인을 기다리세요. 키를 요구하거나 자동으로 활성화하지 마세요.',
  },
  'es-ES': {
    build: 'Crear con el asistente',
    plan: 'Ayúdame a planificar',
    configure: 'Ayúdame a configurar',
    replies: 'Configurar respuestas con IA',
    diagnose: 'Investigar el fallo',
    review: 'Analizar estos datos',
    buildRequest:
      'Pregunta la finalidad y la plataforma del bot. Revisa modelos y extensiones y sugiere la opción más sencilla. Tras mi aprobación, crea el bot desactivado y configura sus respuestas. Yo lo probaré y activaré.',
    planRequest:
      'Pregunta mi objetivo y sugiere los pasos mínimos con los recursos del espacio.',
    knowledgeRequest:
      'Pregunta qué material importar y qué preguntas responder. Revisa los motores y modelos disponibles y propone ajustes.',
    extensionRequest:
      'Pregunta qué necesito, revisa las extensiones instaladas y recomienda solo las necesarias, con permisos y costes.',
    configureRequest:
      'Pregunta qué quiero cambiar, revisa los ajustes y propone el cambio mínimo. Aplícalo tras mi aprobación.',
    repliesRequest:
      'Revisa las reglas, el modelo y el conocimiento del bot. Pregunta cómo debe responder e indica qué otros bots se verían afectados. Tras mi aprobación, configura las respuestas y sugiere una prueba.',
    diagnoseRequest:
      'Investiga el fallo en modo de solo lectura. Separa hechos y suposiciones, indica el siguiente paso y cómo verificarlo. No cambies ajustes ni pidas claves.',
    reviewRequest:
      'Analiza solo los datos del ámbito indicado. Señala anomalías, prioridades y datos que faltan. No cambies ajustes.',
    confirm:
      'Muestra los valores anteriores y nuevos y el alcance del cambio. Espera mi aprobación. No pidas claves ni actives nada automáticamente.',
  },
  'pt-BR': {
    build: 'Criar com o assistente',
    plan: 'Ajudar a planejar',
    configure: 'Ajudar a configurar',
    replies: 'Configurar respostas com IA',
    diagnose: 'Investigar falha',
    review: 'Analisar estes dados',
    buildRequest:
      'Pergunte a finalidade e a plataforma do bot. Confira modelos e extensões e sugira a opção mais simples. Após minha aprovação, crie o bot desativado e configure as respostas. Eu vou testá-lo e ativá-lo.',
    planRequest:
      'Pergunte meu objetivo e sugira os passos mínimos com os recursos do espaço.',
    knowledgeRequest:
      'Pergunte o que importar e quais perguntas responder. Confira os mecanismos e modelos disponíveis e sugira configurações.',
    extensionRequest:
      'Verifique minhas necessidades e as extensões instaladas. Recomende apenas o que falta, explicando permissões e custos.',
    configureRequest:
      'Pergunte o que quero mudar, confira os ajustes e proponha a menor alteração. Aplique após minha aprovação.',
    repliesRequest:
      'Confira regras, modelo e conhecimento do bot. Pergunte como ele deve responder e mostre quais outros bots serão afetados. Após minha aprovação, configure as respostas e sugira um teste.',
    diagnoseRequest:
      'Investigue a falha em modo somente leitura. Separe fatos de hipóteses, sugira o próximo passo e como verificar. Não altere ajustes nem peça chaves.',
    reviewRequest:
      'Analise apenas os dados indicados abaixo. Aponte anomalias, prioridades e dados ausentes. Não altere ajustes.',
    confirm:
      'Mostre os valores anteriores e novos e o impacto. Aguarde minha aprovação. Não peça chaves nem ative automaticamente.',
  },
  'ru-RU': {
    build: 'Создать с помощником',
    plan: 'Помочь с планом',
    configure: 'Помочь настроить',
    replies: 'Настроить ответы с ИИ',
    diagnose: 'Разобрать ошибку',
    review: 'Анализ данных',
    buildRequest:
      'Спроси о задаче бота и платформе. Проверь модели и расширения, предложи самый простой вариант. После одобрения создай выключенного бота и настрой ответы. Проверку и включение оставь мне.',
    planRequest:
      'Уточни цель и предложи минимум шагов с текущими ресурсами пространства.',
    knowledgeRequest:
      'Уточни материалы и вопросы, изучи доступные движки базы знаний и модели, предложи настройки.',
    extensionRequest:
      'Уточни потребности и проверь установленные расширения. Предложи только недостающие, объясни права и расходы.',
    configureRequest:
      'Уточни цель, проверь настройки и предложи минимальные изменения. Примени после одобрения.',
    repliesRequest:
      'Проверь правила ответов, модель и базу знаний бота. Уточни желаемый ответ, покажи влияние на других ботов. После одобрения настрой и предложи пример для проверки.',
    diagnoseRequest:
      'Разбери сбой в режиме чтения. Отдели факты от предположений, предложи следующий шаг и способ проверки. Не меняй настройки и не запрашивай ключи.',
    reviewRequest:
      'Проанализируй только указанные данные. Покажи отклонения, приоритеты и недостающие данные. Не меняй настройки.',
    confirm:
      'Покажи значения до и после, объясни последствия и дождись моего одобрения. Не запрашивай ключи и не запускай автоматически.',
  },
  'vi-VN': {
    build: 'Tạo cùng trợ lý',
    plan: 'Giúp tôi lập kế hoạch',
    configure: 'Giúp tôi cấu hình',
    replies: 'Thiết lập trả lời với AI',
    diagnose: 'Điều tra lỗi',
    review: 'Phân tích dữ liệu',
    buildRequest:
      'Hỏi về mục đích và nền tảng của bot. Kiểm tra mô hình và tiện ích để đề xuất cách đơn giản nhất. Sau khi được duyệt, tạo bot ở trạng thái tắt và thiết lập trả lời. Tôi sẽ thử và bật bot.',
    planRequest:
      'Hỏi mục tiêu và đề xuất các bước tối thiểu với tài nguyên hiện có.',
    knowledgeRequest:
      'Hỏi tài liệu cần nhập và các câu hỏi cần trả lời. Kiểm tra công cụ tri thức và mô hình để đề xuất cấu hình.',
    extensionRequest:
      'Hỏi nhu cầu và kiểm tra tiện ích đã cài. Chỉ đề xuất phần còn thiếu, giải thích quyền và chi phí.',
    configureRequest:
      'Hỏi điều cần đổi, kiểm tra cài đặt và đề xuất thay đổi nhỏ nhất. Áp dụng sau khi tôi duyệt.',
    repliesRequest:
      'Kiểm tra quy tắc, mô hình và kho tri thức của bot. Hỏi cách trả lời mong muốn, nêu các bot bị ảnh hưởng. Sau khi được duyệt, thiết lập và đề xuất tin nhắn thử.',
    diagnoseRequest:
      'Điều tra lỗi ở chế độ chỉ đọc. Phân biệt bằng chứng với phỏng đoán và đề xuất bước tiếp theo cùng cách kiểm tra. Không đổi cài đặt hay hỏi khóa.',
    reviewRequest:
      'Chỉ phân tích dữ liệu trong phạm vi dưới đây. Nêu bất thường, ưu tiên và dữ liệu còn thiếu. Không đổi cài đặt.',
    confirm:
      'Hiển thị giá trị trước và sau cùng phạm vi ảnh hưởng. Chờ tôi xác nhận. Không hỏi khóa hoặc tự động kích hoạt.',
  },
  'th-TH': {
    build: 'สร้างด้วยผู้ช่วย',
    plan: 'ช่วยวางแผน',
    configure: 'ช่วยตั้งค่า',
    replies: 'ตั้งค่าการตอบด้วย AI',
    diagnose: 'ช่วยหาสาเหตุ',
    review: 'วิเคราะห์ข้อมูล',
    buildRequest:
      'ถามเป้าหมายและแพลตฟอร์มของบอต ตรวจโมเดลและส่วนขยายแล้วเสนอวิธีที่ง่ายที่สุด เมื่ออนุมัติแล้วให้สร้างบอตที่ปิดใช้งานและตั้งค่าการตอบ ให้ฉันทดสอบและเปิดใช้งานเอง',
    planRequest:
      'ถามเป้าหมายและเสนอขั้นตอนน้อยที่สุดโดยใช้ทรัพยากรในพื้นที่ทำงาน',
    knowledgeRequest:
      'ถามว่าจะนำเข้าข้อมูลใดและตอบคำถามอะไร ตรวจเครื่องมือความรู้และโมเดลที่มีแล้วเสนอการตั้งค่า',
    extensionRequest:
      'ถามความต้องการและตรวจส่วนขยายที่ติดตั้ง แนะนำเฉพาะที่ขาดพร้อมอธิบายสิทธิ์และค่าใช้จ่าย',
    configureRequest:
      'ถามสิ่งที่ต้องการเปลี่ยน ตรวจการตั้งค่า เสนอการเปลี่ยนแปลงน้อยที่สุดและดำเนินการหลังอนุมัติ',
    repliesRequest:
      'ตรวจเงื่อนไขการตอบ โมเดลและฐานความรู้ของบอต ถามว่าต้องการให้ตอบอย่างไรและแจ้งผลต่อบอตอื่น หลังอนุมัติให้ตั้งค่าและแนะนำข้อความทดสอบ',
    diagnoseRequest:
      'ตรวจปัญหาแบบอ่านอย่างเดียว แยกข้อเท็จจริงกับข้อสันนิษฐาน แนะนำขั้นตอนถัดไปและวิธีตรวจสอบ ห้ามเปลี่ยนการตั้งค่าหรือขอคีย์',
    reviewRequest:
      'วิเคราะห์เฉพาะข้อมูลตามขอบเขตด้านล่าง ระบุความผิดปกติ ลำดับการตรวจสอบและข้อมูลที่ขาด ห้ามเปลี่ยนการตั้งค่า',
    confirm:
      'แสดงค่าก่อนและหลังพร้อมผลกระทบแล้วรอฉันอนุมัติ ห้ามขอคีย์หรือเปิดใช้งานโดยอัตโนมัติ',
  },
} as const;
