"""Whether a platform lets a bot speak first, and the limits it sets.

Scheduled tasks, chat reminders and workflow sends start conversations: the user did not
just write. Platforms differ a lot in whether that is allowed (a time window after the
user's last message, a monthly quota, nothing at all). This catalog is what the WebUI shows
next to a bot and what an Agent is told when it sets a reminder.

Levels:
- ``yes``      the bot may send at any time, within rate limits;
- ``limited``  only under conditions (a window after the user's message, prior contact, a quota);
- ``unknown``  no catalog entry (custom or plugin adapters).

Figures come from the platforms' official developer documentation as checked on
2026-12-02 (``checked``); platforms change them, so each entry links its source.
"""

from __future__ import annotations

CHECKED = '2026-12-02'

# Notes are short facts in the UI languages the catalog carries; others fall back to en_US.
_CATALOG: dict[str, dict] = {
    'zalo': {
        'level': 'limited',
        'notes': [
            {
                'en_US': 'Use a Zalo chat ID. A QR-linked bot can only message its owner.',
                'zh_Hans': '使用 Zalo 会话 ID 发送。扫码绑定的机器人只能向绑定人发送消息。',
                'zh_Hant': '使用 Zalo 對話 ID 傳送。掃碼綁定的機器人只能傳訊給綁定者。',
                'ja_JP': 'Zalo のチャット ID を指定します。QR で連携したボットの送信先は所有者のみです。',
                'vi_VN': 'Dùng ID cuộc trò chuyện Zalo. Bot liên kết bằng mã QR chỉ gửi được tin nhắn cho chủ sở hữu.',
                'ru_RU': 'Укажите ID чата Zalo. Бот, подключённый по QR-коду, может писать только владельцу.',
                'es_ES': 'Usa el ID del chat de Zalo. Un bot vinculado por QR solo puede escribir a su propietario.',
                'pt_BR': 'Use o ID da conversa do Zalo. Um bot vinculado por QR só envia mensagens ao proprietário.',
                'ko_KR': 'Zalo 채팅 ID를 사용하세요. QR로 연결한 봇은 소유자에게만 메시지를 보낼 수 있습니다.',
                'th_TH': 'ใช้ ID แชท Zalo โดยบอทที่เชื่อมต่อด้วย QR จะส่งข้อความถึงเจ้าของได้เท่านั้น',
            }
        ],
        'source': 'https://bot.zaloplatforms.com/',
        'checked': '2026-12-14',
    },
    'qqofficial': {
        'level': 'limited',
        'notes': [
            {
                'en_US': 'Replies to a message are allowed for 60 minutes (up to 4 in private chats, 5 in groups).',
                'zh_Hans': '收到消息后 60 分钟内可以回复（私聊最多 4 条，群聊 5 条）。',
                'zh_Hant': '收到訊息後 60 分鐘內可以回覆（私聊最多 4 則，群聊 5 則）。',
                'ja_JP': 'メッセージ受信後 60 分間は返信できます（個人チャット最大 4 件、グループ 5 件）。',
                'es_ES': 'Se permite responder a un mensaje durante 60 minutos (hasta 4 en chats privados '
                'y 5 en grupos).',
                'ru_RU': 'Отвечать на сообщение можно в течение 60 минут (до 4 в личных чатах, до 5 в группах).',
                'th_TH': 'ตอบกลับข้อความได้ภายใน 60 นาที (สูงสุด 4 ข้อความในแชทส่วนตัว และ 5 ข้อความในกลุ่ม)',
                'vi_VN': 'Được phép trả lời tin nhắn trong 60 phút (tối đa 4 tin trong chat riêng, 5 tin trong nhóm).',
                'pt_BR': 'Respostas a uma mensagem são permitidas por 60 minutos (até 4 em chats privados, 5 em grupos).',
                'ko_KR': '메시지를 받은 뒤 60분 동안 답장할 수 있습니다(개인 채팅 최대 4개, 그룹 5개).',
            },
            {
                'en_US': 'Private chats: after that, at most one recall message per window within 30 days '
                "of the user's last message; users can turn proactive messages off.",
                'zh_Hans': '私聊：之后只能在用户最后一次发言后 30 天内按时间段各发 1 条召回消息；用户可以关闭主动消息。',
                'zh_Hant': '私聊：之後只能在使用者最後一次發言後 30 天內按時間段各發 1 則召回訊息；使用者可以關閉主動訊息。',
                'ja_JP': '個人チャット：その後は最後の発言から 30 日以内、期間ごとに 1 件の呼び戻しメッセージのみ。'
                'ユーザーは能動メッセージをオフにできます。',
                'es_ES': 'Chats privados: después, como máximo un mensaje de recuperación por periodo '
                'dentro de los 30 días posteriores al último mensaje del usuario; los usuarios '
                'pueden desactivar los mensajes proactivos.',
                'ru_RU': 'Личные чаты: после этого — не более одного сообщения для возврата на период в '
                'течение 30 дней после последнего сообщения пользователя; пользователи могут '
                'отключить проактивные сообщения.',
                'th_TH': 'แชทส่วนตัว: หลังจากนั้น ส่งข้อความเรียกกลับได้สูงสุด 1 ข้อความต่อช่วงเวลา ภายใน '
                '30 วันหลังข้อความล่าสุดของผู้ใช้ และผู้ใช้สามารถปิดข้อความเชิงรุกได้',
                'vi_VN': 'Chat riêng: sau đó, tối đa một tin nhắn nhắc quay lại cho mỗi khung thời gian '
                'trong vòng 30 ngày kể từ tin nhắn cuối của người dùng; người dùng có thể tắt tin '
                'nhắn chủ động.',
                'pt_BR': 'Chats privados: depois disso, no máximo uma mensagem de retorno por janela, em até 30 dias após a última mensagem do usuário; o usuário pode desativar mensagens proativas.',
                'ko_KR': '개인 채팅: 이후에는 사용자의 마지막 메시지로부터 30일 이내에 구간마다 재참여 메시지를 최대 1개 보낼 수 있으며, 사용자가 능동 메시지를 끌 수 있습니다.',
            },
            {
                'en_US': 'Groups: up to 20 per minute and 1,000 per day per group. Tencent has been tightening '
                'proactive messages; test with your own bot.',
                'zh_Hans': '群聊：每个群每分钟最多 20 条、每天 1000 条。腾讯一直在收紧主动消息，请用自己的机器人实测。',
                'zh_Hant': '群聊：每個群每分鐘最多 20 則、每天 1000 則。騰訊持續收緊主動訊息，請用自己的機器人實測。',
                'ja_JP': 'グループ：1 グループあたり毎分 20 件・1 日 1000 件まで。'
                'Tencent は能動メッセージを制限し続けているため、実際のボットで確認してください。',
                'es_ES': 'Grupos: hasta 20 por minuto y 1000 por día en cada grupo. Tencent ha ido '
                'restringiendo los mensajes proactivos; pruébalo con tu propio bot.',
                'ru_RU': 'Группы: до 20 в минуту и 1000 в день на группу. Tencent продолжает ужесточать '
                'проактивные сообщения; проверьте на своём боте.',
                'th_TH': 'กลุ่ม: สูงสุด 20 ข้อความต่อนาทีและ 1000 ข้อความต่อวันต่อกลุ่ม Tencent '
                'เข้มงวดกับข้อความเชิงรุกมากขึ้นเรื่อย ๆ โปรดทดสอบกับบอทของคุณเอง',
                'vi_VN': 'Nhóm: tối đa 20 tin mỗi phút và 1000 tin mỗi ngày cho mỗi nhóm. Tencent liên tục '
                'siết chặt tin nhắn chủ động; hãy thử với bot của chính bạn.',
                'pt_BR': 'Grupos: até 20 por minuto e 1.000 por dia por grupo. A Tencent vem restringindo mensagens proativas; teste com o seu próprio bot.',
                'ko_KR': '그룹: 그룹당 분당 최대 20개, 하루 1,000개입니다. Tencent가 능동 메시지를 계속 제한하고 있으니 직접 사용하는 봇으로 테스트하세요.',
            },
        ],
        'source': 'https://bot.q.qq.com/wiki/develop/api-v2/server-inter/message/overview.html',
    },
    'officialaccount': {
        'level': 'limited',
        'notes': [
            {
                'en_US': "Customer-service messages: up to 5 within 48 hours after the user's message, "
                'or 3 within 1 minute after a menu click, follow or QR scan.',
                'zh_Hans': '客服消息：用户发消息后 48 小时内最多 5 条；点击菜单、关注或扫码后 1 分钟内最多 3 条。',
                'zh_Hant': '客服訊息：使用者發訊息後 48 小時內最多 5 則；點擊選單、關注或掃碼後 1 分鐘內最多 3 則。',
                'ja_JP': 'カスタマーサービスメッセージ：ユーザーのメッセージから 48 時間以内に最大 5 件、'
                'メニュー操作・フォロー・QR スキャンから 1 分以内に最大 3 件。',
                'es_ES': 'Mensajes de servicio al cliente: hasta 5 en las 48 horas posteriores al mensaje '
                'del usuario, o 3 en el minuto posterior a un clic en el menú, un seguimiento o '
                'un escaneo de QR.',
                'ru_RU': 'Сообщения службы поддержки: до 5 в течение 48 часов после сообщения пользователя '
                'или до 3 в течение 1 минуты после нажатия на меню, подписки или сканирования '
                'QR-кода.',
                'th_TH': 'ข้อความฝ่ายบริการลูกค้า: สูงสุด 5 ข้อความภายใน 48 ชั่วโมงหลังข้อความของผู้ใช้ '
                'หรือสูงสุด 3 ข้อความภายใน 1 นาทีหลังการกดเมนู การติดตาม หรือการสแกน QR',
                'vi_VN': 'Tin nhắn chăm sóc khách hàng: tối đa 5 tin trong 48 giờ sau tin nhắn của người '
                'dùng, hoặc 3 tin trong 1 phút sau khi nhấp menu, theo dõi hoặc quét mã QR.',
                'pt_BR': 'Mensagens de atendimento: até 5 em 48 horas após a mensagem do usuário, ou 3 em 1 minuto após um clique no menu, um follow ou a leitura de um QR code.',
                'ko_KR': '고객 서비스 메시지: 사용자가 메시지를 보낸 뒤 48시간 이내 최대 5개, 메뉴 클릭·팔로우·스캔 후 1분 이내 최대 3개입니다.',
            },
            {
                'en_US': 'Outside that window only certified service accounts can send template messages '
                'or subscription notices the user agreed to.',
                'zh_Hans': '超出这个时间窗后，只有认证服务号能发送模板消息或用户订阅过的通知。',
                'zh_Hant': '超出這個時間窗後，只有認證服務號能傳送範本訊息或使用者訂閱過的通知。',
                'ja_JP': 'それ以外は認証済みサービスアカウントのテンプレートメッセージ、'
                'またはユーザーが登録した通知のみ送信できます。',
                'es_ES': 'Fuera de ese plazo, solo las cuentas de servicio certificadas pueden enviar '
                'mensajes de plantilla o avisos de suscripción que el usuario haya aceptado.',
                'ru_RU': 'Вне этого окна только сертифицированные сервисные аккаунты могут отправлять '
                'шаблонные сообщения или уведомления по подписке, на которую согласился '
                'пользователь.',
                'th_TH': 'นอกช่วงเวลานั้น เฉพาะบัญชีบริการที่ผ่านการรับรองเท่านั้นที่ส่งข้อความเทมเพลตหรือการแจ้งเตือนการสมัครรับที่ผู้ใช้ยินยอมได้',
                'vi_VN': 'Ngoài khoảng thời gian đó, chỉ tài khoản dịch vụ đã xác minh mới có thể gửi tin '
                'nhắn mẫu hoặc thông báo đăng ký mà người dùng đã đồng ý.',
                'pt_BR': 'Fora dessa janela, só contas de serviço certificadas podem enviar mensagens de modelo ou avisos de assinatura que o usuário aceitou.',
                'ko_KR': '이 시간이 지나면 인증된 서비스 계정만 템플릿 메시지나 사용자가 구독한 알림을 보낼 수 있습니다.',
            },
        ],
        'source': 'https://developers.weixin.qq.com/doc/service/api/customer/message/api_sendcustommessage.html',
    },
    'wecom': {
        'level': 'yes',
        'notes': [
            {
                'en_US': "Members in the app's visible range: up to 30 per minute and 1,000 per hour to the "
                'same member; extra messages are dropped.',
                'zh_Hans': '应用可见范围内的成员：同一成员每分钟最多 30 条、每小时 1000 条，超出的消息会被丢弃。',
                'zh_Hant': '應用可見範圍內的成員：同一成員每分鐘最多 30 則、每小時 1000 則，超出的訊息會被捨棄。',
                'ja_JP': 'アプリの表示範囲内のメンバー：同一メンバーへ毎分 30 件・毎時 1000 件まで。超過分は破棄されます。',
                'es_ES': 'Miembros dentro del alcance visible de la aplicación: hasta 30 por minuto y 1000 '
                'por hora al mismo miembro; los mensajes adicionales se descartan.',
                'ru_RU': 'Участники в области видимости приложения: до 30 в минуту и 1000 в час одному и '
                'тому же участнику; лишние сообщения отбрасываются.',
                'th_TH': 'สมาชิกในขอบเขตที่แอปมองเห็น: สูงสุด 30 ข้อความต่อนาทีและ 1000 '
                'ข้อความต่อชั่วโมงถึงสมาชิกคนเดียวกัน ข้อความที่เกินจะถูกทิ้ง',
                'vi_VN': 'Thành viên trong phạm vi hiển thị của ứng dụng: tối đa 30 tin mỗi phút và 1000 '
                'tin mỗi giờ cho cùng một thành viên; tin vượt mức sẽ bị bỏ.',
                'pt_BR': 'Membros no escopo de visibilidade do app: até 30 por minuto e 1.000 por hora para o mesmo membro; mensagens excedentes são descartadas.',
                'ko_KR': '앱 공개 범위 내 멤버: 같은 멤버에게 분당 최대 30개, 시간당 1,000개이며 초과한 메시지는 버려집니다.',
            },
            {
                'en_US': 'Per app per day: licensed seats × 200 recipients.',
                'zh_Hans': '每个应用每天：账号席位数 × 200 人次。',
                'zh_Hant': '每個應用每天：帳號席位數 × 200 人次。',
                'ja_JP': 'アプリごとに 1 日：アカウント席数 × 200 人回。',
                'es_ES': 'Por aplicación y por día: puestos con licencia × 200 destinatarios.',
                'ru_RU': 'На приложение в сутки: число лицензированных мест × 200 получателей.',
                'th_TH': 'ต่อแอปต่อวัน: จำนวนที่นั่งที่มีใบอนุญาต × 200 ผู้รับ',
                'vi_VN': 'Mỗi ứng dụng mỗi ngày: số chỗ được cấp phép × 200 người nhận.',
                'pt_BR': 'Por app por dia: licenças contratadas × 200 destinatários.',
                'ko_KR': '앱당 하루: 라이선스 좌석 수 × 수신자 200명.',
            },
        ],
        'source': 'https://developer.work.weixin.qq.com/document/path/90236',
    },
    'wecombot': {
        'level': 'limited',
        'notes': [
            {
                'en_US': 'Only in long-connection mode, to conversations where the user already wrote to the bot.',
                'zh_Hans': '仅长连接模式可用，且只能发到用户已经给机器人发过消息的会话。',
                'zh_Hant': '僅長連線模式可用，且只能傳到使用者已經給機器人發過訊息的對話。',
                'ja_JP': '長時間接続モードのみ。ユーザーが先にボットへ送信した会話にだけ送れます。',
                'es_ES': 'Solo en modo de conexión larga, y solo a conversaciones en las que el usuario ya '
                'haya escrito al bot.',
                'ru_RU': 'Только в режиме долгого соединения и только в диалоги, где пользователь уже писал боту.',
                'th_TH': 'ใช้ได้เฉพาะโหมดการเชื่อมต่อแบบยาว และส่งได้เฉพาะการสนทนาที่ผู้ใช้เคยส่งข้อความถึงบอทแล้ว',
                'vi_VN': 'Chỉ ở chế độ kết nối dài, và chỉ gửi đến các cuộc trò chuyện mà người dùng đã nhắn cho bot.',
                'pt_BR': 'Somente no modo de conexão longa e para conversas em que o usuário já escreveu para o bot.',
                'ko_KR': '긴 연결 모드에서만 가능하며, 사용자가 봇에게 이미 메시지를 보낸 대화에만 보낼 수 있습니다.',
            },
            {
                'en_US': 'Up to 30 per minute and 1,000 per hour per conversation, shared with replies.',
                'zh_Hans': '每个会话每分钟最多 30 条、每小时 1000 条，与回复共用。',
                'zh_Hant': '每個對話每分鐘最多 30 則、每小時 1000 則，與回覆共用。',
                'ja_JP': '会話ごとに毎分 30 件・毎時 1000 件まで（返信と共通）。',
                'es_ES': 'Hasta 30 por minuto y 1000 por hora por conversación, compartidos con las respuestas.',
                'ru_RU': 'До 30 в минуту и 1000 в час на диалог, лимит общий с ответами.',
                'th_TH': 'สูงสุด 30 ข้อความต่อนาทีและ 1000 ข้อความต่อชั่วโมงต่อการสนทนา ใช้ร่วมกับการตอบกลับ',
                'vi_VN': 'Tối đa 30 tin mỗi phút và 1000 tin mỗi giờ cho mỗi cuộc trò chuyện, dùng chung '
                'với tin trả lời.',
                'pt_BR': 'Até 30 por minuto e 1.000 por hora por conversa, limite compartilhado com as respostas.',
                'ko_KR': '대화당 분당 최대 30개, 시간당 1,000개이며 답장과 한도를 공유합니다.',
            },
        ],
        'source': 'https://developer.work.weixin.qq.com/document/path/101463',
    },
    'wecomcs': {
        'level': 'limited',
        'notes': [
            {
                'en_US': "Only within 48 hours after the customer's last message, up to 5 messages.",
                'zh_Hans': '只能在客户最后一次发消息后 48 小时内发送，最多 5 条。',
                'zh_Hant': '只能在客戶最後一次發訊息後 48 小時內傳送，最多 5 則。',
                'ja_JP': '顧客の最後のメッセージから 48 時間以内、最大 5 件まで。',
                'es_ES': 'Solo en las 48 horas posteriores al último mensaje del cliente, hasta 5 mensajes.',
                'ru_RU': 'Только в течение 48 часов после последнего сообщения клиента, не более 5 сообщений.',
                'th_TH': 'ส่งได้เฉพาะภายใน 48 ชั่วโมงหลังข้อความล่าสุดของลูกค้า สูงสุด 5 ข้อความ',
                'vi_VN': 'Chỉ trong 48 giờ sau tin nhắn cuối của khách hàng, tối đa 5 tin.',
                'pt_BR': 'Somente em até 48 horas após a última mensagem do cliente, no máximo 5 mensagens.',
                'ko_KR': '고객의 마지막 메시지로부터 48시간 이내에만 최대 5개까지 보낼 수 있습니다.',
            },
        ],
        'source': 'https://developer.work.weixin.qq.com/document/path/94677',
    },
    'lark': {
        'level': 'yes',
        'notes': [
            {
                'en_US': "Users within the app's availability; in groups the bot must be a member allowed to speak.",
                'zh_Hans': '对应用可用范围内的用户；群聊中机器人需要在群里且允许发言。',
                'zh_Hant': '對應用可用範圍內的使用者；群聊中機器人需要在群裡且允許發言。',
                'ja_JP': 'アプリの利用範囲内のユーザー。グループではボットが参加し発言を許可されている必要があります。',
                'es_ES': 'Usuarios dentro del alcance de disponibilidad de la aplicación; en grupos, el '
                'bot debe ser miembro con permiso para hablar.',
                'ru_RU': 'Пользователи в области доступности приложения; в группах бот должен быть '
                'участником с правом писать.',
                'th_TH': 'ผู้ใช้ภายในขอบเขตที่แอปใช้งานได้ ในกลุ่มบอทต้องเป็นสมาชิกที่ได้รับอนุญาตให้พูด',
                'vi_VN': 'Người dùng trong phạm vi khả dụng của ứng dụng; trong nhóm, bot phải là thành '
                'viên được phép nhắn tin.',
                'pt_BR': 'Usuários dentro da disponibilidade do app; em grupos, o bot precisa ser um membro com permissão para falar.',
                'ko_KR': '앱 사용 가능 범위 내 사용자에게 보낼 수 있습니다. 그룹에서는 봇이 발언 권한이 있는 멤버여야 합니다.',
            },
            {
                'en_US': 'Up to 5 per second per user and per group.',
                'zh_Hans': '每个用户、每个群每秒最多 5 条。',
                'zh_Hant': '每個使用者、每個群每秒最多 5 則。',
                'ja_JP': 'ユーザーごと・グループごとに毎秒 5 件まで。',
                'es_ES': 'Hasta 5 por segundo por usuario y por grupo.',
                'ru_RU': 'До 5 в секунду на пользователя и на группу.',
                'th_TH': 'สูงสุด 5 ข้อความต่อวินาทีต่อผู้ใช้และต่อกลุ่ม',
                'vi_VN': 'Tối đa 5 tin mỗi giây cho mỗi người dùng và mỗi nhóm.',
                'pt_BR': 'Até 5 por segundo por usuário e por grupo.',
                'ko_KR': '사용자당, 그룹당 초당 최대 5개.',
            },
        ],
        'source': 'https://open.feishu.cn/document/server-docs/im-v1/message/create',
    },
    'dingtalk': {
        'level': 'yes',
        'notes': [
            {
                'en_US': 'The bot must be installed in the organization with one-on-one messages enabled.',
                'zh_Hans': '机器人需要已安装到组织并开启单聊能力。',
                'zh_Hant': '機器人需要已安裝到組織並開啟單聊能力。',
                'ja_JP': 'ボットが組織にインストールされ、1 対 1 メッセージが有効である必要があります。',
                'es_ES': 'El bot debe estar instalado en la organización con los mensajes uno a uno habilitados.',
                'ru_RU': 'Бот должен быть установлен в организации с включёнными личными сообщениями.',
                'th_TH': 'ต้องติดตั้งบอทในองค์กรและเปิดใช้งานข้อความแบบตัวต่อตัว',
                'vi_VN': 'Bot phải được cài đặt trong tổ chức và bật tin nhắn một-một.',
                'pt_BR': 'O bot precisa estar instalado na organização com mensagens individuais ativadas.',
                'ko_KR': '봇이 조직에 설치되어 있고 일대일 메시지가 켜져 있어야 합니다.',
            },
            {
                'en_US': 'Group webhook robots: up to 20 per minute, then throttled for 10 minutes.',
                'zh_Hans': '群自定义机器人（Webhook）：每分钟最多 20 条，超出后限流 10 分钟。',
                'zh_Hant': '群自訂機器人（Webhook）：每分鐘最多 20 則，超出後限流 10 分鐘。',
                'ja_JP': 'グループの Webhook ボット：毎分 20 件まで。超えると 10 分間制限されます。',
                'es_ES': 'Robots webhook de grupo: hasta 20 por minuto; después se limitan durante 10 minutos.',
                'ru_RU': 'Webhook-роботы групп: до 20 в минуту, затем ограничение на 10 минут.',
                'th_TH': 'หุ่นยนต์ Webhook ของกลุ่ม: สูงสุด 20 ข้อความต่อนาที หลังจากนั้นจะถูกจำกัดเป็นเวลา 10 นาที',
                'vi_VN': 'Robot webhook của nhóm: tối đa 20 tin mỗi phút, sau đó bị giới hạn trong 10 phút.',
                'pt_BR': 'Robôs de webhook de grupo: até 20 por minuto; depois disso, ficam limitados por 10 minutos.',
                'ko_KR': '그룹 Webhook 로봇: 분당 최대 20개이며, 초과하면 10분 동안 제한됩니다.',
            },
        ],
        'source': 'https://open.dingtalk.com/document/orgapp/custom-robots-send-group-messages',
    },
    'telegram': {
        'level': 'limited',
        'notes': [
            {
                'en_US': 'A user must have started the bot, or added it to the group, before it can write.',
                'zh_Hans': '用户需要先启动机器人或把它拉进群，机器人才能发消息。',
                'zh_Hant': '使用者需要先啟動機器人或把它拉進群，機器人才能發訊息。',
                'ja_JP': 'ユーザーが先にボットを開始するか、グループに追加している必要があります。',
                'es_ES': 'Un usuario debe haber iniciado el bot, o haberlo añadido al grupo, antes de que '
                'pueda escribir.',
                'ru_RU': 'Пользователь должен сначала запустить бота или добавить его в группу, только '
                'тогда бот сможет писать.',
                'th_TH': 'ผู้ใช้ต้องเริ่มบอทหรือเพิ่มบอทเข้ากลุ่มก่อน บอทจึงจะส่งข้อความได้',
                'vi_VN': 'Người dùng phải khởi động bot hoặc thêm bot vào nhóm trước thì bot mới có thể nhắn tin.',
                'pt_BR': 'O usuário precisa ter iniciado o bot, ou adicionado o bot ao grupo, antes que ele possa escrever.',
                'ko_KR': '사용자가 먼저 봇을 시작했거나 그룹에 추가해야 봇이 메시지를 보낼 수 있습니다.',
            },
            {
                'en_US': 'About 1 message per second per chat, 20 per minute per group, 30 per second in total.',
                'zh_Hans': '每个会话约每秒 1 条，每个群每分钟 20 条，总计每秒约 30 条。',
                'zh_Hant': '每個對話約每秒 1 則，每個群每分鐘 20 則，總計每秒約 30 則。',
                'ja_JP': 'チャットごとに毎秒約 1 件、グループごとに毎分 20 件、全体で毎秒約 30 件。',
                'es_ES': 'Aproximadamente 1 mensaje por segundo por chat, 20 por minuto por grupo y 30 por '
                'segundo en total.',
                'ru_RU': 'Примерно 1 сообщение в секунду на чат, 20 в минуту на группу и 30 в секунду всего.',
                'th_TH': 'ประมาณ 1 ข้อความต่อวินาทีต่อแชท 20 ข้อความต่อนาทีต่อกลุ่ม และรวม 30 ข้อความต่อวินาที',
                'vi_VN': 'Khoảng 1 tin mỗi giây cho mỗi cuộc chat, 20 tin mỗi phút cho mỗi nhóm và tổng '
                'cộng 30 tin mỗi giây.',
                'pt_BR': 'Cerca de 1 mensagem por segundo por chat, 20 por minuto por grupo e 30 por segundo no total.',
                'ko_KR': '채팅당 초당 약 1개, 그룹당 분당 20개, 전체 초당 30개.',
            },
        ],
        'source': 'https://core.telegram.org/bots/faq',
    },
    'discord': {
        'level': 'yes',
        'notes': [
            {
                'en_US': 'Channels the bot can post in; direct messages fail when the user does not accept them.',
                'zh_Hans': '可以发到机器人有权限的频道；用户不接受私信时私信会失败。',
                'zh_Hant': '可以傳到機器人有權限的頻道；使用者不接受私訊時私訊會失敗。',
                'ja_JP': '投稿権限のあるチャンネルに送れます。ユーザーが DM を受け付けない場合 DM は失敗します。',
                'es_ES': 'Canales en los que el bot puede publicar; los mensajes directos fallan cuando el '
                'usuario no los acepta.',
                'ru_RU': 'Каналы, где бот может писать; личные сообщения не доставляются, если '
                'пользователь их не принимает.',
                'th_TH': 'ช่องที่บอทโพสต์ได้ ข้อความส่วนตัวจะล้มเหลวหากผู้ใช้ไม่รับ',
                'vi_VN': 'Các kênh mà bot có thể đăng; tin nhắn trực tiếp sẽ thất bại khi người dùng không chấp nhận.',
                'pt_BR': 'Canais em que o bot pode publicar; mensagens diretas falham quando o usuário não as aceita.',
                'ko_KR': '봇이 게시할 수 있는 채널에 보낼 수 있습니다. 사용자가 다이렉트 메시지를 허용하지 않으면 전송에 실패합니다.',
            },
            {
                'en_US': 'Up to 50 requests per second per bot; per-channel limits come with each response.',
                'zh_Hans': '每个机器人每秒最多 50 次请求；各频道的限额随响应返回。',
                'zh_Hant': '每個機器人每秒最多 50 次請求；各頻道的限額隨回應傳回。',
                'ja_JP': 'ボットごとに毎秒 50 リクエストまで。チャンネルごとの制限はレスポンスで通知されます。',
                'es_ES': 'Hasta 50 solicitudes por segundo por bot; los límites por canal se indican en '
                'cada respuesta.',
                'ru_RU': 'До 50 запросов в секунду на бота; лимиты по каналам приходят в каждом ответе.',
                'th_TH': 'สูงสุด 50 คำขอต่อวินาทีต่อบอท ขีดจำกัดต่อช่องจะแนบมากับแต่ละการตอบกลับ',
                'vi_VN': 'Tối đa 50 yêu cầu mỗi giây cho mỗi bot; giới hạn theo từng kênh được trả về cùng '
                'mỗi phản hồi.',
                'pt_BR': 'Até 50 requisições por segundo por bot; os limites por canal vêm em cada resposta.',
                'ko_KR': '봇당 초당 최대 50개 요청이며, 채널별 한도는 각 응답에 포함됩니다.',
            },
        ],
        'source': 'https://docs.discord.com/developers/topics/rate-limits',
    },
    'slack': {
        'level': 'yes',
        'notes': [
            {
                'en_US': 'The bot must be in the channel; about 1 message per second per channel.',
                'zh_Hans': '机器人需要在频道中；每个频道约每秒 1 条。',
                'zh_Hant': '機器人需要在頻道中；每個頻道約每秒 1 則。',
                'ja_JP': 'ボットがチャンネルに参加している必要があります。チャンネルごとに毎秒約 1 件。',
                'es_ES': 'El bot debe estar en el canal; aproximadamente 1 mensaje por segundo por canal.',
                'ru_RU': 'Бот должен быть в канале; примерно 1 сообщение в секунду на канал.',
                'th_TH': 'บอทต้องอยู่ในช่อง ประมาณ 1 ข้อความต่อวินาทีต่อช่อง',
                'vi_VN': 'Bot phải ở trong kênh; khoảng 1 tin mỗi giây cho mỗi kênh.',
                'pt_BR': 'O bot precisa estar no canal; cerca de 1 mensagem por segundo por canal.',
                'ko_KR': '봇이 채널에 참여해 있어야 하며, 채널당 초당 약 1개입니다.',
            },
        ],
        'source': 'https://docs.slack.dev/reference/methods/chat.postMessage',
    },
    'line': {
        'level': 'limited',
        'notes': [
            {
                'en_US': 'Only to users who added the account as a friend and did not block it.',
                'zh_Hans': '只能发给加了好友且没有屏蔽账号的用户。',
                'zh_Hant': '只能傳給加了好友且沒有封鎖帳號的使用者。',
                'ja_JP': '友だち追加済みでブロックしていないユーザーにのみ送れます。',
                'es_ES': 'Solo a usuarios que añadieron la cuenta como amigo y no la han bloqueado.',
                'ru_RU': 'Только пользователям, которые добавили аккаунт в друзья и не заблокировали его.',
                'th_TH': 'ส่งได้เฉพาะผู้ใช้ที่เพิ่มบัญชีเป็นเพื่อนและไม่ได้บล็อก',
                'vi_VN': 'Chỉ gửi cho người dùng đã thêm tài khoản làm bạn và chưa chặn.',
                'pt_BR': 'Somente para usuários que adicionaram a conta como amiga e não a bloquearam.',
                'ko_KR': '계정을 친구로 추가하고 차단하지 않은 사용자에게만 보낼 수 있습니다.',
            },
            {
                'en_US': 'Push messages use the monthly quota of your LINE plan (Japan free plan: 200 per month); '
                'replies are free.',
                'zh_Hans': '主动推送占用 LINE 套餐的每月额度（日本免费方案每月 200 条）；回复不计数。',
                'zh_Hant': '主動推播佔用 LINE 方案的每月額度（日本免費方案每月 200 則）；回覆不計數。',
                'ja_JP': 'プッシュメッセージは LINE プランの月間通数を消費します（日本の無料プランは月 200 通）。返信は無料です。',
                'es_ES': 'Los mensajes push usan la cuota mensual de tu plan de LINE (plan gratuito de '
                'Japón: 200 al mes); las respuestas son gratuitas.',
                'ru_RU': 'Push-сообщения расходуют месячную квоту вашего тарифа LINE (бесплатный тариф в '
                'Японии: 200 в месяц); ответы бесплатны.',
                'th_TH': 'ข้อความ Push ใช้โควตารายเดือนของแพ็กเกจ LINE ของคุณ (แพ็กเกจฟรีในญี่ปุ่น: 200 '
                'ข้อความต่อเดือน) การตอบกลับไม่เสียค่าใช้จ่าย',
                'vi_VN': 'Tin nhắn push dùng hạn mức hằng tháng của gói LINE của bạn (gói miễn phí tại '
                'Nhật: 200 tin mỗi tháng); tin trả lời miễn phí.',
                'pt_BR': 'Mensagens push consomem a cota mensal do seu plano LINE (plano gratuito no Japão: 200 por mês); respostas são gratuitas.',
                'ko_KR': '푸시 메시지는 LINE 요금제의 월 할당량을 사용합니다(일본 무료 요금제: 월 200개). 답장은 무료입니다.',
            },
        ],
        'source': 'https://developers.line.biz/en/docs/messaging-api/pricing/',
    },
    'whatsapp': {
        'level': 'limited',
        'notes': [
            {
                'en_US': 'Free-form replies are only allowed inside the 24-hour customer service window, '
                'which opens with every message the user sends.',
                'zh_Hans': '只能在 24 小时客服窗口内发送自由消息；用户每发来一条消息，窗口都会重新计时。',
                'zh_Hant': '只能在 24 小時客服視窗內傳送自由訊息；使用者每傳來一則訊息，視窗都會重新計時。',
                'ja_JP': '自由形式の返信は 24 時間のカスタマーサービスウィンドウ内でのみ可能です。'
                'ユーザーがメッセージを送るたびにウィンドウは再開します。',
                'es_ES': 'Las respuestas de formato libre solo se permiten dentro de la ventana de servicio '
                'al cliente de 24 horas, que se abre con cada mensaje del usuario.',
                'ru_RU': 'Сообщения в свободной форме разрешены только в 24-часовом окне обслуживания '
                'клиентов, которое открывается каждым сообщением пользователя.',
                'th_TH': 'ข้อความแบบอิสระส่งได้เฉพาะภายในหน้าต่างบริการลูกค้า 24 ชั่วโมง ซึ่งเปิดใหม่ทุกครั้งที่ผู้ใช้ส่งข้อความ',
                'vi_VN': 'Tin nhắn tự do chỉ được gửi trong cửa sổ chăm sóc khách hàng 24 giờ, '
                'mở lại mỗi khi người dùng gửi tin nhắn.',
                'pt_BR': 'Respostas livres só são permitidas dentro da janela de atendimento de 24 horas, que reabre a cada mensagem enviada pelo usuário.',
                'ko_KR': '자유 형식 답장은 24시간 고객 서비스 시간 안에서만 가능하며, 사용자가 메시지를 보낼 때마다 다시 시작됩니다.',
            },
            {
                'en_US': 'Outside that window only approved template messages can be sent; '
                'a free-form message can never start a conversation.',
                'zh_Hans': '窗口之外只能发送已审核通过的模板消息；自由消息不能用来发起对话。',
                'zh_Hant': '視窗之外只能傳送已審核通過的範本訊息；自由訊息不能用來發起對話。',
                'ja_JP': 'ウィンドウ外では承認済みテンプレートメッセージのみ送信でき、'
                '自由形式のメッセージで会話を開始することはできません。',
                'es_ES': 'Fuera de esa ventana solo se pueden enviar plantillas aprobadas; '
                'un mensaje de formato libre nunca puede iniciar una conversación.',
                'ru_RU': 'Вне окна можно отправлять только одобренные шаблонные сообщения; '
                'сообщение в свободной форме не может начать диалог.',
                'th_TH': 'นอกหน้าต่างนั้นส่งได้เฉพาะข้อความเทมเพลตที่อนุมัติแล้ว ข้อความแบบอิสระไม่สามารถเริ่มการสนทนาได้',
                'vi_VN': 'Ngoài cửa sổ đó chỉ có thể gửi tin nhắn mẫu đã được phê duyệt; '
                'tin nhắn tự do không thể mở đầu cuộc trò chuyện.',
                'pt_BR': 'Fora dessa janela só é possível enviar mensagens de modelo aprovadas; uma mensagem livre nunca pode iniciar uma conversa.',
                'ko_KR': '이 시간이 지나면 승인된 템플릿 메시지만 보낼 수 있으며, 자유 형식 메시지로 대화를 시작할 수 없습니다.',
            },
        ],
        'source': 'https://developers.facebook.com/documentation/business-messaging/whatsapp/pricing/non-template-messages.md',
    },
    'kook': {
        'level': 'yes',
        'notes': [
            {
                'en_US': 'Up to 10,000 messages per day per developer account, across all its bots.',
                'zh_Hans': '每个开发者账号每天最多 10000 条，所有机器人共用。',
                'zh_Hant': '每個開發者帳號每天最多 10000 則，所有機器人共用。',
                'ja_JP': '開発者アカウントごとに 1 日 10000 件まで（全ボット共通）。',
                'es_ES': 'Hasta 10000 mensajes por día por cuenta de desarrollador, entre todos sus bots.',
                'ru_RU': 'До 10000 сообщений в день на аккаунт разработчика, суммарно по всем его ботам.',
                'th_TH': 'สูงสุด 10000 ข้อความต่อวันต่อบัญชีนักพัฒนา รวมทุกบอทของบัญชีนั้น',
                'vi_VN': 'Tối đa 10000 tin mỗi ngày cho mỗi tài khoản nhà phát triển, tính chung cho tất '
                'cả bot của tài khoản đó.',
                'pt_BR': 'Até 10.000 mensagens por dia por conta de desenvolvedor, somando todos os seus bots.',
                'ko_KR': '개발자 계정당 하루 최대 10,000개이며, 모든 봇이 공유합니다.',
            },
        ],
        'source': 'https://developer.kookapp.cn/doc/rate-limit',
    },
    'aiocqhttp': {
        'level': 'yes',
        'notes': [
            {
                'en_US': 'Unofficial client: no published limits, but frequent proactive messages risk restrictions '
                'on the QQ account.',
                'zh_Hans': '非官方客户端：没有公开限额，但频繁主动发消息可能导致 QQ 账号被风控。',
                'zh_Hant': '非官方用戶端：沒有公開限額，但頻繁主動發訊息可能導致 QQ 帳號被風控。',
                'ja_JP': '非公式クライアント：公開された制限はありませんが、頻繁な能動メッセージは QQ アカウントの制限につながる恐れがあります。',
                'es_ES': 'Cliente no oficial: no hay límites publicados, pero los mensajes proactivos '
                'frecuentes ponen en riesgo la cuenta de QQ de sufrir restricciones.',
                'ru_RU': 'Неофициальный клиент: опубликованных лимитов нет, но частые проактивные '
                'сообщения могут привести к ограничениям аккаунта QQ.',
                'th_TH': 'ไคลเอนต์ที่ไม่เป็นทางการ: ไม่มีขีดจำกัดที่เผยแพร่ แต่การส่งข้อความเชิงรุกบ่อยครั้งเสี่ยงให้บัญชี QQ ถูกจำกัด',
                'vi_VN': 'Ứng dụng khách không chính thức: không có giới hạn được công bố, nhưng gửi tin '
                'nhắn chủ động thường xuyên có nguy cơ khiến tài khoản QQ bị hạn chế.',
                'pt_BR': 'Cliente não oficial: não há limites publicados, mas mensagens proativas frequentes podem levar a restrições na conta do QQ.',
                'ko_KR': '비공식 클라이언트: 공개된 한도는 없지만 능동 메시지를 자주 보내면 QQ 계정이 제한될 수 있습니다.',
            },
        ],
        'source': None,
    },
    'personal_wechat': {
        'level': 'yes',
        'notes': [
            {
                'en_US': 'Unofficial protocol: proactive messages risk restrictions on the WeChat account.',
                'zh_Hans': '非官方协议：主动发消息可能导致微信账号受限。',
                'zh_Hant': '非官方協定：主動發訊息可能導致微信帳號受限。',
                'ja_JP': '非公式プロトコル：能動メッセージは WeChat アカウントの制限につながる恐れがあります。',
                'es_ES': 'Protocolo no oficial: los mensajes proactivos ponen en riesgo la cuenta de '
                'WeChat de sufrir restricciones.',
                'ru_RU': 'Неофициальный протокол: проактивные сообщения могут привести к ограничениям аккаунта WeChat.',
                'th_TH': 'โปรโตคอลที่ไม่เป็นทางการ: การส่งข้อความเชิงรุกเสี่ยงให้บัญชี WeChat ถูกจำกัด',
                'vi_VN': 'Giao thức không chính thức: tin nhắn chủ động có nguy cơ khiến tài khoản WeChat bị hạn chế.',
                'pt_BR': 'Protocolo não oficial: mensagens proativas podem levar a restrições na conta do WeChat.',
                'ko_KR': '비공식 프로토콜: 능동 메시지로 인해 WeChat 계정이 제한될 수 있습니다.',
            },
        ],
        'source': None,
    },
    'satori': {
        'level': 'yes',
        'notes': [
            {
                'en_US': 'Follows the rules of the platform behind the Satori server.',
                'zh_Hans': '遵循 Satori 服务后端所连平台的规则。',
                'zh_Hant': '遵循 Satori 服務後端所連平台的規則。',
                'ja_JP': 'Satori サーバーの背後にあるプラットフォームのルールに従います。',
                'es_ES': 'Sigue las reglas de la plataforma que hay detrás del servidor Satori.',
                'ru_RU': 'Действуют правила платформы, которая стоит за сервером Satori.',
                'th_TH': 'เป็นไปตามกฎของแพลตฟอร์มที่อยู่เบื้องหลังเซิร์ฟเวอร์ Satori',
                'vi_VN': 'Tuân theo quy tắc của nền tảng đứng sau máy chủ Satori.',
                'pt_BR': 'Segue as regras da plataforma por trás do servidor Satori.',
                'ko_KR': 'Satori 서버에 연결된 플랫폼의 규칙을 따릅니다.',
            },
        ],
        'source': 'https://satori.js.org/en-US/advanced/passive.html',
    },
    'matrix': {
        'level': 'yes',
        'notes': [
            {
                'en_US': 'Rooms the bot has joined; the homeserver rate-limits (Synapse default: about one message '
                'every 5 seconds, bursts of 10).',
                'zh_Hans': '机器人已加入的房间；受 Homeserver 限流（Synapse 默认约每 5 秒 1 条，可突发 10 条）。',
                'zh_Hant': '機器人已加入的房間；受 Homeserver 限流（Synapse 預設約每 5 秒 1 則，可突發 10 則）。',
                'ja_JP': 'ボットが参加しているルーム。ホームサーバーの制限あり（Synapse 既定は約 5 秒に 1 件、バースト 10 件）。',
                'es_ES': 'Salas a las que el bot se ha unido; el Homeserver limita la frecuencia (Synapse '
                'por defecto: aproximadamente un mensaje cada 5 segundos, con ráfagas de 10).',
                'ru_RU': 'Комнаты, в которые вошёл бот; Homeserver ограничивает частоту (по умолчанию в '
                'Synapse: примерно одно сообщение раз в 5 секунд, всплески до 10).',
                'th_TH': 'ห้องที่บอทเข้าร่วมแล้ว Homeserver จำกัดอัตราการส่ง (ค่าเริ่มต้นของ Synapse: '
                'ประมาณ 1 ข้อความทุก 5 วินาที ส่งต่อเนื่องได้ 10 ข้อความ)',
                'vi_VN': 'Các phòng mà bot đã tham gia; Homeserver giới hạn tần suất (mặc định của '
                'Synapse: khoảng một tin mỗi 5 giây, cho phép bùng phát 10 tin).',
                'pt_BR': 'Salas em que o bot entrou; o homeserver limita a frequência (padrão do Synapse: cerca de uma mensagem a cada 5 segundos, rajadas de 10).',
                'ko_KR': '봇이 참여한 방에 보낼 수 있습니다. Homeserver가 속도를 제한합니다(Synapse 기본값: 약 5초당 1개, 순간 최대 10개).',
            },
        ],
        'source': 'https://element-hq.github.io/synapse/latest/usage/configuration/config_documentation.html',
    },
    'mattermost': {
        'level': 'yes',
        'notes': [
            {
                'en_US': 'Server rate limiting is off by default; when on, 10 requests per second.',
                'zh_Hans': '服务器限流默认关闭；开启后默认每秒 10 次请求。',
                'zh_Hant': '伺服器限流預設關閉；開啟後預設每秒 10 次請求。',
                'ja_JP': 'サーバーのレート制限は既定でオフ。有効時は毎秒 10 リクエスト。',
                'es_ES': 'La limitación de frecuencia del servidor está desactivada por defecto; cuando se '
                'activa, 10 solicitudes por segundo.',
                'ru_RU': 'Ограничение частоты на сервере по умолчанию выключено; при включении — 10 '
                'запросов в секунду.',
                'th_TH': 'การจำกัดอัตราของเซิร์ฟเวอร์ปิดอยู่โดยค่าเริ่มต้น เมื่อเปิดใช้งานคือ 10 คำขอต่อวินาที',
                'vi_VN': 'Giới hạn tần suất của máy chủ mặc định tắt; khi bật là 10 yêu cầu mỗi giây.',
                'pt_BR': 'A limitação de taxa do servidor vem desativada por padrão; quando ativada, 10 requisições por segundo.',
                'ko_KR': '서버 속도 제한은 기본적으로 꺼져 있으며, 켜면 초당 10개 요청입니다.',
            },
        ],
        'source': 'https://docs.mattermost.com/administration-guide/configure/rate-limiting-configuration-settings.html',
    },
    'http_bot': {
        'level': 'yes',
        'notes': [
            {
                'en_US': 'Posted to your callback URL; no platform limits.',
                'zh_Hans': '发送到你的回调地址，没有平台限额。',
                'zh_Hant': '傳送到你的回呼網址，沒有平台限額。',
                'ja_JP': 'コールバック URL に送信されます。プラットフォームの制限はありません。',
                'es_ES': 'Se envía a tu URL de callback; sin límites de la plataforma.',
                'ru_RU': 'Отправляется на ваш callback URL; ограничений платформы нет.',
                'th_TH': 'ส่งไปยัง Callback URL ของคุณ ไม่มีขีดจำกัดจากแพลตฟอร์ม',
                'vi_VN': 'Được gửi đến URL callback của bạn; không có giới hạn từ nền tảng.',
                'pt_BR': 'Enviado para a sua URL de callback; sem limites de plataforma.',
                'ko_KR': '콜백 URL로 전송되며 플랫폼 한도는 없습니다.',
            },
        ],
        'source': None,
    },
    'web_chat': {
        'level': 'limited',
        'notes': [
            {
                'en_US': 'Only reaches visitors whose chat page is open at that moment.',
                'zh_Hans': '只能送达当时开着聊天页面的访客。',
                'zh_Hant': '只能送達當時開著聊天頁面的訪客。',
                'ja_JP': 'その時点でチャットページを開いている訪問者にのみ届きます。',
                'es_ES': 'Solo llega a los visitantes que tienen abierta la página de chat en ese momento.',
                'ru_RU': 'Доходит только до посетителей, у которых в этот момент открыта страница чата.',
                'th_TH': 'ส่งถึงเฉพาะผู้เข้าชมที่เปิดหน้าแชทอยู่ในขณะนั้น',
                'vi_VN': 'Chỉ đến được những khách truy cập đang mở trang chat vào lúc đó.',
                'pt_BR': 'Só chega a visitantes que estão com a página de chat aberta naquele momento.',
                'ko_KR': '그 시점에 채팅 페이지를 열어 둔 방문자에게만 전달됩니다.',
            },
        ],
        'source': None,
    },
}

# Adapter names as bots store them -> catalog entry.
_ALIASES = {
    'onebot-v11': 'aiocqhttp',
    'openclaw_weixin': 'personal_wechat',
    'openclaw-weixin': 'personal_wechat',
    'LINE': 'line',
    'wechatpad': 'personal_wechat',
    'http-bot': 'http_bot',
    'websocket': 'web_chat',
    'web_page_bot': 'web_chat',
}


def platform_key(adapter: str | None) -> str | None:
    if not adapter:
        return None
    name = adapter
    for suffix in ('-omni', '-eba'):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
    name = _ALIASES.get(name, name)
    return name if name in _CATALOG else None


def proactive_info(adapter: str | None) -> dict:
    """What the WebUI shows for an adapter: level, notes (I18nObjects), source and check date."""
    key = platform_key(adapter)
    if key is None:
        return {'level': 'unknown', 'notes': [], 'source': None, 'checked': CHECKED}
    entry = _CATALOG[key]
    return {
        'level': entry['level'],
        'notes': [dict(note) for note in entry['notes']],
        'source': entry['source'],
        'checked': entry.get('checked', CHECKED),
    }


def proactive_summary(adapter: str | None, language: str = 'en_US') -> dict:
    """The same in one language, for a model that has to tell the user."""
    info = proactive_info(adapter)
    return {
        'level': info['level'],
        'notes': [note.get(language) or note['en_US'] for note in info['notes']],
    }
