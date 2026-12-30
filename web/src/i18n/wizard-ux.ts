export const wizardUx = {
  'zh-Hans': {
    canAnswer: '按设定的角色回答问题',
    try: '和机器人试聊',
    personal: '帮我把今天的安排按优先级排个序。你需要哪些信息？',
    team: '新同事刚加入团队，你能帮他们做哪些事？',
    companion: '你好，用你的方式打个招呼吧。',
    customer: '我想咨询一个比较复杂的问题，怎么联系人工客服？',
    general: '你好，能介绍一下你能做什么吗？',
    testNotice: '使用当前模型试聊，可能消耗额度。',
    diagnose: '让 AI 助手排查回复问题',
    diagnoseRequest:
      '刚接入的机器人「{{bot}}」试聊效果不符合预期。请先问我看到了什么，再检查模型和回复设置，修改前先向我确认。',
  },
  'en-US': {
    canAnswer: 'Answer questions in its assigned role',
    try: 'Try a chat',
    personal: 'Help me prioritize my day. What information do you need?',
    team: 'What can you do for a teammate who just joined?',
    companion: 'Hi! Say hello in your own style.',
    customer: 'I have a complicated question. How can I reach a person?',
    general: 'Hi! What can you help me with?',
    testNotice: 'This test uses your current model and may consume credits.',
    diagnose: 'Troubleshoot replies with the AI assistant',
    diagnoseRequest:
      'My new bot “{{bot}}” didn’t respond as expected in the test chat. Ask what happened, then check its model and reply settings. Confirm with me before making changes.',
  },
  'zh-Hant': {
    canAnswer: '依照設定的角色回答問題',
    try: '和機器人試聊',
    personal: '幫我安排今天的優先順序。你需要哪些資訊？',
    team: '新同事剛加入團隊，你能幫他們做哪些事？',
    companion: '你好，用你的方式打個招呼吧。',
    customer: '我想詢問一個比較複雜的問題，怎麼聯絡真人客服？',
    general: '你好，可以介紹一下你能做什麼嗎？',
    testNotice: '使用目前的模型試聊，可能消耗額度。',
    diagnose: '讓 AI 助手排查回覆問題',
    diagnoseRequest:
      '剛接入的機器人「{{bot}}」試聊結果不如預期。請先詢問我看到了什麼，再檢查模型和回覆設定，修改前先向我確認。',
  },
  'ja-JP': {
    canAnswer: '設定された役割に沿って質問に答える',
    try: 'ボットと試しに話す',
    personal: '今日の予定に優先順位をつけたいです。どんな情報が必要ですか？',
    team: 'チームに加わったばかりの人に何をしてあげられますか？',
    companion: 'こんにちは！あなたらしく挨拶してみて。',
    customer: '少し複雑な質問があります。担当者への連絡方法を教えてください。',
    general: 'こんにちは！どんなことができますか？',
    testNotice: '現在のモデルを使うため、クレジットを消費する場合があります。',
    diagnose: '返信の問題を AI アシスタントに相談',
    diagnoseRequest:
      '設定したボット「{{bot}}」がテストで期待どおりに返信しません。まず状況を聞いてから、モデルと返信の設定を確認してください。変更前に確認をお願いします。',
  },
  'ko-KR': {
    canAnswer: '설정한 역할에 맞게 질문에 답변',
    try: '봇과 대화해 보기',
    personal: '오늘 일정의 우선순위를 정하고 싶어요. 어떤 정보가 필요한가요?',
    team: '팀에 막 합류한 동료에게 어떤 도움을 줄 수 있나요?',
    companion: '안녕! 너만의 방식으로 인사해 줘.',
    customer:
      '조금 복잡한 질문이 있어요. 상담원에게 연락하려면 어떻게 해야 하나요?',
    general: '안녕하세요! 어떤 도움을 줄 수 있나요?',
    testNotice: '현재 모델을 사용하므로 크레딧이 소모될 수 있습니다.',
    diagnose: 'AI 어시스턴트와 응답 문제 해결',
    diagnoseRequest:
      '새 봇 “{{bot}}”이 테스트 채팅에서 예상대로 응답하지 않았어요. 먼저 상황을 물어본 뒤 모델과 응답 설정을 확인해 주세요. 변경 전에는 제 동의를 받아 주세요.',
  },
  'es-ES': {
    canAnswer: 'Responder preguntas según su función',
    try: 'Probar el chat',
    personal:
      'Ayúdame a priorizar mis tareas de hoy. ¿Qué información necesitas?',
    team: '¿Cómo puedes ayudar a una persona que acaba de unirse al equipo?',
    companion: '¡Hola! Salúdame a tu manera.',
    customer:
      'Tengo una pregunta complicada. ¿Cómo puedo hablar con una persona?',
    general: '¡Hola! ¿En qué puedes ayudarme?',
    testNotice: 'La prueba usa tu modelo actual y puede consumir créditos.',
    diagnose: 'Revisar las respuestas con el asistente de IA',
    diagnoseRequest:
      'Mi nuevo bot «{{bot}}» no respondió como esperaba en la prueba. Pregúntame qué pasó y revisa el modelo y los ajustes de respuesta. Pídeme confirmación antes de cambiar nada.',
  },
  'pt-BR': {
    canAnswer: 'Responder a perguntas de acordo com sua função',
    try: 'Testar o chat',
    personal:
      'Ajude a priorizar minhas tarefas de hoje. De quais informações você precisa?',
    team: 'Como você pode ajudar alguém que acabou de entrar na equipe?',
    companion: 'Oi! Diga olá do seu jeito.',
    customer: 'Tenho uma dúvida complicada. Como posso falar com um atendente?',
    general: 'Oi! Como você pode me ajudar?',
    testNotice: 'O teste usa o modelo atual e pode consumir créditos.',
    diagnose: 'Revisar as respostas com o assistente de IA',
    diagnoseRequest:
      'Meu novo bot “{{bot}}” não respondeu como eu esperava no teste. Pergunte o que aconteceu e confira o modelo e as configurações de resposta. Peça minha confirmação antes de fazer alterações.',
  },
  'ru-RU': {
    canAnswer: 'Отвечать на вопросы в рамках заданной роли',
    try: 'Проверить чат',
    personal:
      'Помоги мне расставить приоритеты на сегодня. Что тебе для этого нужно?',
    team: 'Как ты можешь помочь новому сотруднику нашей команды?',
    companion: 'Привет! Поздоровайся со мной в своём стиле.',
    customer: 'У меня сложный вопрос. Как связаться с оператором?',
    general: 'Привет! Чем ты можешь мне помочь?',
    testNotice:
      'Проверка использует текущую модель и может расходовать кредиты.',
    diagnose: 'Разобрать ответы с ИИ-помощником',
    diagnoseRequest:
      'Новый бот «{{bot}}» в тестовом чате ответил не так, как ожидалось. Спроси, что произошло, затем проверь модель и настройки ответов. Согласуй со мной любые изменения.',
  },
  'th-TH': {
    canAnswer: 'ตอบคำถามตามบทบาทที่กำหนด',
    try: 'ทดลองคุยกับบอต',
    personal: 'ช่วยจัดลำดับความสำคัญของงานวันนี้หน่อย ต้องใช้ข้อมูลอะไรบ้าง',
    team: 'คุณจะช่วยเพื่อนร่วมทีมที่เพิ่งเริ่มงานได้อย่างไรบ้าง',
    companion: 'สวัสดี! ลองทักทายในแบบของคุณสิ',
    customer: 'มีคำถามที่ค่อนข้างซับซ้อน ต้องติดต่อเจ้าหน้าที่อย่างไร',
    general: 'สวัสดี! คุณช่วยทำอะไรได้บ้าง',
    testNotice: 'การทดสอบใช้โมเดลปัจจุบันและอาจใช้เครดิต',
    diagnose: 'ให้ผู้ช่วย AI ตรวจสอบปัญหาการตอบกลับ',
    diagnoseRequest:
      'บอตใหม่ “{{bot}}” ตอบไม่ตรงตามที่คาดไว้ในแชตทดสอบ โปรดถามก่อนว่าเกิดอะไรขึ้น แล้วตรวจสอบโมเดลและการตั้งค่าการตอบกลับ ขอให้ยืนยันก่อนแก้ไขทุกครั้ง',
  },
  'vi-VN': {
    canAnswer: 'Trả lời câu hỏi theo vai trò đã đặt',
    try: 'Trò chuyện thử với bot',
    personal:
      'Hãy giúp tôi sắp xếp công việc hôm nay theo mức ưu tiên. Bạn cần thông tin gì?',
    team: 'Bạn có thể giúp gì cho một thành viên mới của nhóm?',
    companion: 'Xin chào! Hãy chào theo phong cách của bạn nhé.',
    customer:
      'Tôi có câu hỏi hơi phức tạp. Làm thế nào để gặp nhân viên hỗ trợ?',
    general: 'Xin chào! Bạn có thể giúp tôi làm gì?',
    testNotice: 'Thử nghiệm dùng mô hình hiện tại và có thể tốn tín dụng.',
    diagnose: 'Nhờ trợ lý AI kiểm tra phản hồi',
    diagnoseRequest:
      'Bot mới “{{bot}}” chưa trả lời như mong đợi khi trò chuyện thử. Hãy hỏi tôi chuyện gì đã xảy ra, rồi kiểm tra mô hình và cài đặt phản hồi. Hãy xin xác nhận trước khi thay đổi.',
  },
};
