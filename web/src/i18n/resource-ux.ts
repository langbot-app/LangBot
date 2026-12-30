export const resourceUx = {
  'en-US': {
    knowledgeName: 'e.g. New hire handbook',
    when: 'When should this task run?',
    review: 'Review',
    knowledgeHint:
      'What questions should this library help answer? Give it a name your team will recognize.',
    fullText:
      'Full-text search works without an embedding model. You can enable vector search later.',
    addDocs:
      'After creating the knowledge base, add documents and test a search.',
    scheduled:
      'Check the time and destination. Once created, this task will run automatically.',
  },
  'zh-Hans': {
    knowledgeName: '例如，新人入职手册',
    when: '什么时候执行任务？',
    review: '确认',
    knowledgeHint:
      '希望这份资料能解答哪些问题？给知识库起一个团队容易识别的名字。',
    fullText: '默认使用全文检索，不需要嵌入模型。以后也可以开启向量检索。',
    addDocs: '创建后，添加文档并试着检索一次。',
    scheduled: '请核对执行时间和对象。创建后，任务会按计划自动运行。',
  },
  'zh-Hant': {
    knowledgeName: '例如，新人入職手冊',
    when: '何時執行任務？',
    review: '確認',
    knowledgeHint:
      '希望這份資料能解答哪些問題？為知識庫取一個團隊容易辨識的名稱。',
    fullText: '預設使用全文檢索，無需嵌入模型。日後也可以開啟向量檢索。',
    addDocs: '建立後，新增文件並試著檢索一次。',
    scheduled: '請核對執行時間和對象。建立後，任務會按排程自動執行。',
  },
  'ja-JP': {
    knowledgeName: '例：新入社員向けハンドブック',
    when: 'いつ実行しますか？',
    review: '確認',
    knowledgeHint:
      'どんな質問に答えるための資料ですか？チームに伝わる名前を付けましょう。',
    fullText:
      '全文検索には埋め込みモデルは不要です。後からベクトル検索も有効にできます。',
    addDocs: '作成後にドキュメントを追加し、検索を試してください。',
    scheduled: '実行時刻と対象を確認してください。作成後は自動で実行されます。',
  },
  'ko-KR': {
    knowledgeName: '예시, 신입 사원 안내서',
    when: '언제 실행할까요?',
    review: '확인',
    knowledgeHint:
      '어떤 질문에 답하기 위한 자료인가요? 팀이 알아보기 쉬운 이름을 지정하세요.',
    fullText:
      '전체 텍스트 검색에는 임베딩 모델이 필요하지 않습니다. 나중에 벡터 검색을 켤 수 있습니다.',
    addDocs: '생성한 후 문서를 추가하고 검색해 보세요.',
    scheduled:
      '실행 시간과 대상을 확인하세요. 생성 후 일정에 따라 자동으로 실행됩니다.',
  },
  'vi-VN': {
    knowledgeName: 'Ví dụ, sổ tay nhân viên mới',
    when: 'Khi nào tác vụ sẽ chạy?',
    review: 'Xác nhận',
    knowledgeHint:
      'Tài liệu sẽ giúp trả lời câu hỏi nào? Hãy đặt tên để nhóm dễ nhận biết.',
    fullText:
      'Tìm kiếm toàn văn không cần mô hình nhúng. Bạn có thể bật tìm kiếm vectơ sau.',
    addDocs: 'Sau khi tạo, hãy thêm tài liệu và thử tìm kiếm.',
    scheduled:
      'Kiểm tra thời gian và đối tượng. Sau khi tạo, tác vụ sẽ tự động chạy theo lịch.',
  },
  'th-TH': {
    knowledgeName: 'เช่น คู่มือพนักงานใหม่',
    when: 'ให้ทำงานนี้เมื่อใด',
    review: 'ตรวจสอบ',
    knowledgeHint:
      'ข้อมูลนี้จะช่วยตอบคำถามอะไรบ้าง ตั้งชื่อที่ทีมของคุณเข้าใจได้ง่าย',
    fullText:
      'การค้นหาแบบเต็มข้อความไม่ต้องใช้โมเดลฝังตัว คุณสามารถเปิดการค้นหาแบบเวกเตอร์ได้ภายหลัง',
    addDocs: 'หลังจากสร้างแล้ว ให้เพิ่มเอกสารและลองค้นหา',
    scheduled:
      'ตรวจสอบเวลาและเป้าหมาย หลังจากสร้างแล้ว งานจะทำงานอัตโนมัติตามกำหนด',
  },
  'es-ES': {
    knowledgeName: 'Ej. Manual de bienvenida',
    when: '¿Cuándo debe ejecutarse la tarea?',
    review: 'Revisar',
    knowledgeHint:
      '¿Qué preguntas debe responder esta base de conocimientos? Elige un nombre que tu equipo reconozca.',
    fullText:
      'La búsqueda de texto completo no necesita un modelo de embeddings. Puedes activar la búsqueda vectorial más tarde.',
    addDocs: 'Tras crear la base, añade documentos y prueba una búsqueda.',
    scheduled:
      'Revisa la hora y el destino. La tarea se ejecutará automáticamente una vez creada.',
  },
  'pt-BR': {
    knowledgeName: 'Ex. Manual de integração',
    when: 'Quando a tarefa deve ser executada?',
    review: 'Revisar',
    knowledgeHint:
      'Quais perguntas esta base deve responder? Escolha um nome que a equipe reconheça.',
    fullText:
      'A pesquisa de texto completo dispensa um modelo de embeddings. Você pode ativar a busca vetorial depois.',
    addDocs: 'Depois de criar a base, adicione documentos e teste uma busca.',
    scheduled:
      'Confira o horário e o destino. A tarefa será executada automaticamente após a criação.',
  },
  'ru-RU': {
    knowledgeName: 'Например, памятка для новичков',
    when: 'Когда запускать задачу?',
    review: 'Проверка',
    knowledgeHint:
      'На какие вопросы должна отвечать база знаний? Выберите понятное команде название.',
    fullText:
      'Для полнотекстового поиска не нужна модель эмбеддингов. Векторный поиск можно включить позже.',
    addDocs: 'После создания добавьте документы и проверьте поиск.',
    scheduled:
      'Проверьте время и цель. После создания задача будет выполняться автоматически по расписанию.',
  },
};
