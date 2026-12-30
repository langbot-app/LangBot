# WeKnora 知识库

在 WeKnora 知识库中检索、上传和删除文档。

在 WeKnora 的「设置 → API 密钥」创建密钥，打开已有知识库，从详情页网址复制其 ID。在 LangBot 新建知识库，选择此引擎，填入 API 地址、密钥和 ID，再在聊天流水线选择该知识库。文件上传后需等待 WeKnora 解析完成才能检索。

Docker 同一网络内请用 WeKnora 服务名，不要用 localhost: `http://weknora-app:8080/api/v1`.
