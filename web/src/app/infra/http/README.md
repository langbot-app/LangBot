# HTTP Client 架构说明

## 概述

HTTP Client 已经重构为更清晰的架构，将通用方法与业务逻辑分离，并为不同的服务创建了独立的客户端。

## 文件结构

- **BaseHttpClient.ts** - 基础 HTTP 客户端类，包含所有通用的 HTTP 方法和拦截器配置
- **BackendClient.ts** - 后端服务客户端，处理与后端 API 的所有交互
- **CloudServiceClient.ts** - 云服务客户端，处理与 cloud service 的交互（如扩展市场）
- **index.ts** - 主入口文件，管理客户端实例的创建和导出

## 使用方法

从 `@/app/infra/http` 导入后端客户端和云服务客户端。首次访问扩展市场时，`getCloudServiceClient()` 会尝试读取后端配置的服务地址。需要同步访问时可使用 `getCloudServiceClientSync()`，初始化完成前它使用默认地址。

```typescript
import { backendClient, getCloudServiceClient } from '@/app/infra/http';

const models = await backendClient.getProviderLLMModels();
const cloudClient = await getCloudServiceClient();
const { plugins } = await cloudClient.searchMarketplaceExtensions({
  query: 'search term',
  page: 1,
  page_size: 10,
});
```

## 特点

1. **清晰的职责分离**
   - BaseHttpClient：通用 HTTP 功能
   - BackendClient：后端 API 业务逻辑
   - CloudServiceClient：云服务 API 业务逻辑

2. **自动初始化**
   - 应用启动时自动从后端获取 cloud service URL
   - 云服务客户端会自动更新 baseURL

3. **类型安全**
   - 所有方法都有完整的 TypeScript 类型定义
   - 请求和响应类型都从 `@/app/infra/entities/api` 导入
