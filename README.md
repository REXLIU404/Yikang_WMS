# 📦 Yikang WMS - AI-Powered Warehouse Management System
# 📦 益康智能仓储管理系统

![Vue](https://img.shields.io/badge/React-18.0%2B-blue.svg)
![TypeScript](https://img.shields.io/badge/TypeScript-5.0%2B-blue.svg)
![FastAPI](https://img.shields.io/badge/FastAPI-0.100%2B-green.svg)
![MySQL](https://img.shields.io/badge/MySQL-8.0%2B-orange.svg)
![Zustand](https://img.shields.io/badge/State-Zustand-yellow.svg)

[🇺🇸 English Version](#english-version) | [🇨🇳 中文版本](#chinese-version)

<p align="center">
  <img src="public/warehouse-hero.jpg" width="600" alt="WarehouseAI Banner" style="border-radius: 8px;" />
</p>

---

## <a name="chinese-version"></a> 🇨🇳 中文版本 (Chinese Version)

### 🌟 项目介绍

Yikang WMS 是一个现代化的全栈智能仓库管理系统。它在传统的进销存管理基础上，深度集成了 **大语言模型 (LLMs) 和 RAG技术**，帮助仓库经理、调度员和操作员更高效地追踪库存、处理波次订单并获取业务洞察。

### 🖥️ 核心功能与页面展示 (UI Showcases)

#### 1. 📊 数据大盘 (Dashboard)
实时业务指标监控（库存、订单、流转率）。图表化展示多仓库分布及高消耗产品预警。
> <img src="public/screenshots/dashboard.png" width="800" alt="Dashboard Preview" style="border-radius: 8px; border: 1px solid #ccc; max-width: 100%; height: auto;" />

#### 2. 📦 智能库存管理 (Inventory Control)
包含多仓库间货位管理，精准到SKU级别。支持跨仓调拨、预留库存管理和低位库存自动报警。
> <img src="public/screenshots/inventory.png" width="800" alt="Inventory Preview" style="border-radius: 8px; border: 1px solid #ccc; max-width: 100%; height: auto;" />

#### 3. 🛒 订单与波次处理 (Sales & Waves)
经销商销售订单全生命周期管理。内置 **波次 (Wave)** 算法，根据同区域、同承运商自动合并订单出库，支持地图路线追踪。
> <img src="public/screenshots/waves.png" width="800" alt="Wave Management Preview" style="border-radius: 8px; border: 1px solid #ccc; max-width: 100%; height: auto;" />

#### 4. 🤖 悬浮 AI 助手 (AI Assistant)
**对话式查询**：使用自然语言分析销量趋势或提取报表。**智能预警与洞察**：根据后端活动日志主动生成报表及异常提醒。可随页面拖拽悬浮的全局助手 UI。
> <img src="public/screenshots/ai_assistant.png" width="800" alt="AI Assistant" style="border-radius: 8px; border: 1px solid #ccc; max-width: 100%; height: auto;" />

### 🛠 技术栈概览

- **前端**: React 18, TypeScript, Vite, Tailwind CSS, shadcn/ui, Zustand
- **后端**: FastAPI (Python), SQLAlchemy, MySQL (支持 SQLite), Passlib (JWT Auth)
- **AI集成**: Dify API (RAG 增强检索)

---

<br/>

## <a name="english-version"></a> 🇺🇸 English Version (English Version)

### 🌟 Introduction

Yikang WMS is a modern, full-stack intelligent Warehouse Management System. Transcending traditional inventory tracking, it deeply integrates **Large Language Models (LLMs) and RAG technology** to assist warehouse managers and operators in tracking inventory, processing order waves, and extracting actionable business insights effectively.

### 🖥️ Core Features & UI Showcases

#### 1. 📊 Dashboard UI
Real-time monitoring of business metrics (stock levels, incoming orders, turnover rates). Graphical visualizations for multi-warehouse distribution and stock-out alerts.
> <img src="public/screenshots/dashboard.png" width="800" alt="Dashboard Preview" style="border-radius: 8px; border: 1px solid #ccc; max-width: 100%; height: auto;" />

#### 2. 📦 Smart Inventory Control
SKU-level tracking supporting intra-warehouse bin management. Cross-warehouse stock transfers, reserve inventory allocations, and automated low-stock warnings.
> <img src="public/screenshots/inventory.png" width="800" alt="Inventory Preview" style="border-radius: 8px; border: 1px solid #ccc; max-width: 100%; height: auto;" />

#### 3. 🛒 Sales & Wave Management
Full lifecycle management for distributor sales orders. **Wave picking algorithms** intelligently group and consolidate orders by region and carrier to maximize outbound efficiency, mapped with shipment tracking.
> <img src="public/screenshots/waves.png" width="800" alt="Wave Management Preview" style="border-radius: 8px; border: 1px solid #ccc; max-width: 100%; height: auto;" />

#### 4. 🤖 Draggable AI Assistant
**Conversational Queries**: Use natural language to analyze sales trends and extract reports via Text-to-SQL logic. **Proactive Insights**: Auto-generates summary reports and detects anomalies based on background activity logs.
> <img src="public/screenshots/ai_assistant.png" width="800" alt="AI Agent UI" style="border-radius: 8px; border: 1px solid #ccc; max-width: 100%; height: auto;" />

### 🛠 Tech Stack Overview

- **Frontend**: React 18, TypeScript, Vite, Tailwind CSS, shadcn/ui, Zustand
- **Backend**: FastAPI (Python), SQLAlchemy, MySQL (SQLite compatible), Passlib (JWT Auth)
- **AI Integration**: Dify API (Retrieval-Augmented Generation)

---

## 🚀 Quick Start / 快速开始

```bash
# 1. 前端依赖 / Frontend deps
npm install

# 2. 后端虚拟环境与依赖 / Backend venv + deps
bash setup.sh

# 3. 配置环境变量 / Configure env (填入 DATABASE_URL, SECRET_KEY)
cp .env.production.example .env

# 4. （可选）灌入本地种子数据 / Seed local demo data
PYTHONPATH=src/Backend python scripts/seed_data.py
# 空库建第一个管理员（注册的账号要管理员审批才能登录）/ First admin on an empty DB
ADMIN_PASSWORD='...' PYTHONPATH=src/Backend python scripts/create_admin.py --username admin --email admin@example.com
# 旧的本地 SQLite 库会一直复用被删掉的用户 id，直到删掉库文件重跑种子重建（后端启动时会记一条警告）/ An old local SQLite DB keeps reusing deleted user ids until you delete it and re-seed (the backend warns at startup)

# 5. 同时启动前后端 / Run both servers
bash start_dev.sh        # backend :8001 + frontend :8080
```

> 本地演示账号（仅本地）/ Local demo accounts: `admin / admin123`, `manager / manager123`, `staff1 / staff123`
> 详细开发约定见 [`CLAUDE.md`](CLAUDE.md)。

---

## 📞 Contact / Maintainer

Maintainer: [Rex Liu]
Repository: [Product_Warehouse]