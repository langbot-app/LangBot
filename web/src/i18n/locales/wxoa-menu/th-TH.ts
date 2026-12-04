export default {
  tab: 'เมนูกำหนดเอง',
  title: 'เมนูกำหนดเองของ Official Account',
  description:
    'แก้ไขปุ่มที่ด้านล่างของแชต Official Account หลังจากเชื่อมต่อบัญชีกับ LangBot แล้ว WeChat จะปิดใช้งานเมนูที่แก้ไขในคอนโซลเว็บ ดังนั้นโปรดเผยแพร่จากที่นี่',
  status: {
    published: 'เผยแพร่แล้ว',
    outOfSync: 'การเปลี่ยนแปลงยังไม่ซิงก์',
    unpublished: 'ยังไม่ซิงก์ไป WeChat',
    unknown: 'ไม่ทราบสถานะการเผยแพร่',
  },
  actions: {
    import: 'นำเข้าจาก WeChat',
    importing: 'กำลังนำเข้า…',
    save: 'บันทึก',
    saving: 'กำลังบันทึก…',
    more: 'การดำเนินการเพิ่มเติม',
    deleteRemote: 'ลบเมนูบน WeChat',
    refresh: 'รีเฟรชสถานะการซิงก์',
    addTop: 'เพิ่มเมนู',
    addSub: 'เพิ่มปุ่มย่อย',
    saveAndSync: 'บันทึกและซิงก์ไป WeChat',
    addTopFull: 'เพิ่มเมนูระดับบนสุด',
    deleteTop: 'ลบเมนูนี้',
    deleteSub: 'ลบปุ่มย่อยนี้',
    moveUp: 'เลื่อนขึ้น',
    moveDown: 'เลื่อนลง',
  },
  unsaved: 'มีการเปลี่ยนแปลงที่ยังไม่บันทึก',
  botDisabled:
    'บอทถูกปิดใช้งาน เปิดใช้งานเพื่อนำเข้า ซิงก์ หรือลบเมนูบน WeChat คุณยังแก้ไขและบันทึกที่นี่ได้',
  validationSummary:
    'ปุ่ม {{count}} รายการยังต้องแก้ไขก่อนจึงจะซิงก์เมนูไป WeChat ได้',
  structure: {
    title: 'โครงสร้างเมนู',
    hint: 'คลิกปุ่มเพื่อแก้ไข ใช้ลูกศรเพื่อจัดลำดับใหม่',
    needsFix: 'ต้องตรวจสอบ',
    subFull: 'ปุ่มย่อยเต็มแล้ว (สูงสุด {{max}})',
    topFull: 'เมนูระดับบนสุดเต็มแล้ว (สูงสุด {{max}})',
  },
  empty: {
    title: 'ยังไม่มีเมนู',
    description:
      'นำเข้าเมนูที่คุณมีอยู่แล้วบน WeChat หรือเริ่มใหม่ตั้งแต่ต้น มีปุ่มระดับบนสุดได้สูงสุด 3 ปุ่ม และแต่ละปุ่มมีปุ่มย่อยได้สูงสุด 5 ปุ่ม',
  },
  preview: {
    title: 'ตัวอย่าง',
    hint: 'คลิกปุ่มในตัวอย่างเพื่อดูสิ่งที่ผู้ใช้จะได้รับ',
    welcome: 'สวัสดี มีอะไรให้ช่วยไหม',
    clickedReply: '(การแตะ "{{name}}" จะตอบกลับอัตโนมัติ)',
    clickedAi: '(การแตะ "{{name}}" จะส่งข้อความนี้แทนผู้ใช้)',
    aiReply: 'AI ตอบข้อความนี้โดยใช้การตั้งค่าแชตของคุณ',
    opensUrl: 'เปิดหน้าเว็บ: {{url}}',
    opensMiniprogram: 'เปิดมินิโปรแกรม: {{appid}}',
    eventSent:
      'ส่งเหตุการณ์ {{key}} ซึ่งจัดการโดยโปรเซสเซอร์ที่ผูกไว้ในการกำหนดเส้นทางเหตุการณ์',
    empty: '(ว่าง)',
  },
  editor: {
    title: 'การตั้งค่าปุ่ม',
    noSelection: 'เลือกปุ่มในโครงสร้างเมนูหรือในตัวอย่างเพื่อแก้ไข',
    name: 'ชื่อปุ่ม',
    nameBytes: '{{used}}/{{max}} ไบต์ (อักษรจีนหนึ่งตัวประมาณ 3 ไบต์)',
    type: 'เมื่อแตะ',
    topLevel: 'เมนูระดับบนสุด',
    subLevel: 'ปุ่มย่อย',
    defaultTopName: 'เมนู {{n}}',
    defaultSubName: 'รายการ {{n}}',
    subButtons: 'ปุ่มย่อย ({{count}}/{{max}})',
    groupHint:
      'การแตะเมนูระดับบนสุดจะเปิดปุ่มย่อยของเมนูนั้นและไม่ทริกเกอร์สิ่งใดด้วยตัวเอง เพิ่ม จัดลำดับ และลบปุ่มย่อยได้ในโครงสร้างเมนู',
  },
  types: {
    group: {
      label: 'เปิดปุ่มย่อย',
      description: 'จัดกลุ่มหลายปุ่มไว้ในเมนูเดียว',
    },
    view: { label: 'เปิดหน้าเว็บ', description: 'ไปยัง URL' },
    miniprogram: {
      label: 'เปิดมินิโปรแกรม',
      description: 'เปิดหน้าหนึ่งของมินิโปรแกรมที่เชื่อมโยงไว้',
    },
    reply: {
      label: 'ตอบกลับด้วยข้อความคงที่',
      description: 'ตอบกลับด้วยข้อความที่ตั้งไว้ล่วงหน้า โดยไม่เรียก AI',
    },
    ai: {
      label: 'ให้ AI ตอบกลับ',
      description: 'ส่งข้อความแทนผู้ใช้และให้ AI ตอบ',
    },
    event: {
      label: 'ทริกเกอร์เหตุการณ์ (ขั้นสูง)',
      description: 'จัดการโดย Agent หรือปลั๊กอินผ่านการกำหนดเส้นทางเหตุการณ์',
    },
    unsupported: {
      label: 'ประเภทที่ไม่รองรับ',
      description:
        'ปุ่มข่าว รูปภาพ และเนื้อหาอื่น ๆ จากคอนโซล WeChat โปรดเปลี่ยนเป็นประเภทอื่น',
    },
  },
  fields: {
    url: 'URL',
    urlPlaceholder: 'https://example.com',
    appid: 'AppID ของมินิโปรแกรม',
    appidPlaceholder: 'wx1234567890abcdef',
    pagepath: 'พาธหน้าของมินิโปรแกรม',
    pagepathPlaceholder: 'pages/index/index',
    fallbackUrl: 'หน้าเว็บสำรอง',
    fallbackUrlHint:
      'ไคลเอนต์ WeChat รุ่นเก่าที่เปิดมินิโปรแกรมไม่ได้จะเปิด URL นี้แทน',
    replyText: 'ข้อความตอบกลับ',
    replyTextPlaceholder: 'เช่น เราเปิดวันจันทร์ถึงศุกร์ 9:00-18:00',
    replyTextHint: 'ผู้ใช้จะได้รับข้อความนี้ทันทีหลังแตะ โดยไม่ใช้เครดิต AI',
    aiText: 'ข้อความที่ส่งถึง AI',
    aiTextPlaceholder: 'เช่น เล่าเกี่ยวกับผลิตภัณฑ์ของคุณให้ฟังหน่อย',
    aiTextHint:
      'LangBot จะถือว่านี่เป็นข้อความจากผู้ใช้ และให้ไปป์ไลน์แชตหรือ Agent ปัจจุบันตอบ',
    eventKey: 'คีย์เหตุการณ์',
    eventKeyPlaceholder: 'ORDER_QUERY',
    eventKeyHint:
      'การแตะจะส่งเหตุการณ์ platform.specific (officialaccount.CLICK) ซึ่ง EventKey เป็นค่านี้ เพิ่มการผูกใน การตั้งค่า → การกำหนดเส้นทางเหตุการณ์ และกรองตาม EventKey เพื่อส่งให้ Agent',
    copyFilter: 'คัดลอกตัวกรอง',
    filterCopied: 'คัดลอกตัวกรองแล้ว',
  },
  errors: {
    nameRequired: 'ใส่ชื่อปุ่ม',
    nameTooLong: 'ชื่อยาวเกินไป',
    urlInvalid: 'URL ต้องขึ้นต้นด้วย http:// หรือ https://',
    urlTooLong: 'URL ต้องไม่เกิน 1024 ไบต์',
    appidRequired: 'ใส่ AppID ของมินิโปรแกรม',
    pagepathRequired: 'ใส่พาธหน้าของมินิโปรแกรม',
    textRequired: 'ใส่ข้อความ',
    textTooLong: 'ข้อความต้องไม่เกิน 2000 ตัวอักษร',
    keyRequired: 'ใส่คีย์เหตุการณ์',
    keyReserved: 'คีย์เหตุการณ์ต้องไม่ขึ้นต้นด้วย lb:',
    keyTooLong: 'คีย์เหตุการณ์ต้องไม่เกิน 128 ไบต์',
    groupEmpty: 'เพิ่มปุ่มย่อยอย่างน้อยหนึ่งปุ่ม',
    unsupported: 'เปลี่ยนเป็นประเภทปุ่มที่รองรับ',
  },
  importConfirm: {
    title: 'แทนที่เมนูปัจจุบันด้วยเมนูจาก WeChat หรือไม่?',
    confirm: 'นำเข้า',
    description:
      'อ่านเมนูที่อยู่บน Official Account ในขณะนี้ (รวมถึงเมนูที่แก้ไขในคอนโซลเว็บและถูก WeChat ปิดใช้งาน) แล้วบันทึกลงใน LangBot โดยแทนที่เมนูที่นี่ เมนูจะไปถึง WeChat ก็ต่อเมื่อคุณคลิก บันทึกและซิงก์ไป WeChat',
  },
  deleteConfirm: {
    title: 'ลบเมนูบน WeChat หรือไม่?',
    description:
      'แชต Official Account จะไม่แสดงเมนูอีกต่อไป เมนูที่บันทึกใน LangBot จะยังคงอยู่และเผยแพร่ใหม่ได้',
    confirm: 'ลบ',
  },
  toasts: {
    saved: 'บันทึกเมนูแล้ว',
    imported:
      'นำเข้าและบันทึกลงใน LangBot แล้ว โปรดตรวจสอบ แล้วคลิก บันทึกและซิงก์ไป WeChat',
    importedEmpty: 'ขณะนี้บัญชีไม่มีเมนู',
    importWarnings: 'ปุ่ม {{count}} รายการต้องแก้ไข',
    deleted: 'ลบเมนูบน WeChat แล้ว',
    saveFailed: 'บันทึกเมนูไม่สำเร็จ',
    importFailed: 'นำเข้าไม่สำเร็จ',
    deleteFailed: 'ลบไม่สำเร็จ',
    savedBotDisabled:
      'บันทึกแล้ว เปิดใช้งานบอทและบันทึกอีกครั้งเพื่อซิงก์ไป WeChat',
    savedNotSynced: 'บันทึกลงใน LangBot แล้ว แต่ยังซิงก์ไป WeChat ไม่ได้',
    synced: 'บันทึกและซิงก์ไป WeChat แล้ว',
    syncFailed: 'บันทึกลงใน LangBot แล้ว แต่ซิงก์ไป WeChat ไม่สำเร็จ',
  },
  wechatErrors: {
    credentials: 'AppID หรือ AppSecret ไม่ถูกต้อง โปรดตรวจสอบการตั้งค่าบอท',
    ipWhitelist:
      'IP ขาออกของเซิร์ฟเวอร์ LangBot ไม่อยู่ในรายการ IP ที่อนุญาตของบัญชี คัดลอกที่อยู่ใต้ "IP Whitelist" ในแท็บการตั้งค่า แล้วเพิ่มลงในรายการ IP ที่อนุญาตของ API ในแพลตฟอร์มนักพัฒนา WeChat',
    unauthorized:
      'บัญชีนี้ไม่มีสิทธิ์ใช้ API เมนูกำหนดเอง บัญชีสมาชิก (subscription account) ที่ไม่ได้รับการยืนยันมักไม่มีสิทธิ์นี้ ส่วนบัญชีบริการและบัญชีสมาชิกที่ยืนยันแล้วมีสิทธิ์',
    url: 'URL ไม่ถูกต้อง โปรดตรวจสอบ URL ในปุ่มของคุณ',
    buttonCount: 'จำนวนปุ่มเกินข้อจำกัดของ WeChat',
    buttonName: 'ชื่อปุ่มยาวเกินไป',
    buttonKey: 'คีย์เหตุการณ์ไม่เป็นไปตามข้อจำกัดของ WeChat',
    miniprogram:
      'มินิโปรแกรมไม่ได้เชื่อมโยงกับบัญชีนี้ โปรดเชื่อมโยงในคอนโซล WeChat ก่อน',
    noMenu: 'บัญชีไม่มีเมนูที่เผยแพร่ผ่าน API',
    generic: 'WeChat ส่งข้อผิดพลาด {{errcode}}: {{errmsg}}',
  },
};
