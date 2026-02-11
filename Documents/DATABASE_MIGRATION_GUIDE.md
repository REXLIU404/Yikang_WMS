# 数据库迁移操作指南

> [!IMPORTANT]
> 本指南用于将 Yikang WMS 系统切换到新数据库并初始化数据

---

## 📋 操作流程概览

```mermaid
flowchart TD
    A[1. 准备新数据库] --> B[2. 更新配置文件]
    B --> C[3. 运行建表SQL]
    C --> D[4. 重启后端服务]
    D --> E[5. 验证连接]
    E --> F[6. 导入数据]
```

---

## 🔧 Step 1: 准备新数据库

### 1.1 创建新数据库（MySQL）

在 MySQL 控制台或客户端执行：

```sql
-- 创建新数据库
CREATE DATABASE yikang_wms_new 
  CHARACTER SET utf8mb4 
  COLLATE utf8mb4_unicode_ci;

-- 确认创建成功
SHOW DATABASES LIKE 'yikang_wms%';
```

### 1.2 获取新数据库连接信息

记录以下信息：

- **主机地址**: `your-new-rds-endpoint.rds.aliyuncs.com`
- **端口**: `3306`
- **数据库名**: `yikang_wms_new`
- **用户名**: `your_username`
- **密码**: `your_password`

---

## 🔧 Step 2: 更新配置文件

### 2.1 更新开发环境配置 (.env)

编辑 `/Users/liu/Desktop/Yikang product_warehouse/.env`：

```bash
# 修改 DATABASE_URL 为新数据库地址
# 格式: mysql+pymysql://用户名:密码@主机地址:端口/数据库名

# 旧配置（注释掉）
# DATABASE_URL="mysql+pymysql://rex:Liuyerong729!@rm-zf80cj27ot21b1f2exo.mysql.kualalumpur.rds.aliyuncs.com:3306/warehouse_test_data"

# 新配置（替换为你的新数据库信息）
DATABASE_URL="mysql+pymysql://用户名:密码@新数据库地址:3306/新数据库名"
```

### 2.2 更新生产环境配置 (.env.production)

编辑 `/Users/liu/Desktop/Yikang product_warehouse/.env.production`：

```bash
# 同样修改 DATABASE_URL
DATABASE_URL="mysql+pymysql://用户名:密码@新数据库地址:3306/新数据库名"
```

> [!WARNING]
> 请确保密码中的特殊字符进行 URL 编码，例如 `@` 需要写成 `%40`

---

## 🔧 Step 3: 运行建表 SQL

### 3.1 使用 MySQL 客户端执行 SQL

**方法 A: 命令行**

```bash
# 连接到新数据库并执行 SQL 文件
mysql -h 新数据库地址 -P 3306 -u 用户名 -p 新数据库名 < "/Users/liu/Desktop/Yikang product_warehouse/Documents/migrations/complete_database_setup.sql"
```

**方法 B: 使用 MySQL Workbench / Navicat**

1. 打开数据库客户端
2. 连接到新数据库
3. 打开文件: `Documents/migrations/complete_database_setup.sql`
4. 执行全部 SQL

**方法 C: 使用 Python 脚本**

```bash
cd "/Users/liu/Desktop/Yikang product_warehouse"

# 激活虚拟环境
source .venv/bin/activate

# 使用 Python 执行
python -c "
from sqlalchemy import create_engine, text

# 替换为你的新数据库连接
DATABASE_URL = 'mysql+pymysql://用户名:密码@新数据库地址:3306/新数据库名'
engine = create_engine(DATABASE_URL)

with open('Documents/migrations/complete_database_setup.sql', 'r') as f:
    sql = f.read()

# 分割并执行每条语句
with engine.connect() as conn:
    for statement in sql.split(';'):
        if statement.strip():
            try:
                conn.execute(text(statement))
            except Exception as e:
                print(f'Error: {e}')
    conn.commit()
    print('数据库初始化完成!')
"
```

### 3.2 验证表创建成功

```sql
-- 连接新数据库后执行
SHOW TABLES;

-- 应该看到 16 张表
-- 检查表行数
SELECT 
  (SELECT COUNT(*) FROM users) as users_count,
  (SELECT COUNT(*) FROM products) as products_count,
  (SELECT COUNT(*) FROM warehouses) as warehouses_count,
  (SELECT COUNT(*) FROM distributors) as distributors_count;
```

---

## 🔧 Step 4: 重启后端服务

### 4.1 停止当前服务

```bash
# 如果使用 systemd
sudo systemctl stop yikang-wms

# 或者如果是手动启动的进程
# 找到进程并停止
ps aux | grep uvicorn
kill -9 <进程ID>
```

### 4.2 启动后端服务

```bash
cd "/Users/liu/Desktop/Yikang product_warehouse"

# 激活虚拟环境
source .venv/bin/activate

# 方式1: 使用启动脚本
./start_backend.sh

# 方式2: 直接运行
cd src/Backend
uvicorn app.main:app --host 127.0.0.1 --port 8001 --reload
```

---

## 🔧 Step 5: 验证连接

### 5.1 检查后端日志

启动后查看控制台输出，确认：

- ✅ 没有数据库连接错误
- ✅ 显示 "Application startup complete"

### 5.2 测试 API 接口

```bash
# 测试健康检查
curl http://localhost:8001/api/v1/health

# 测试获取产品列表
curl http://localhost:8001/api/v1/products

# 测试登录 (使用初始数据中的管理员账号)
curl -X POST http://localhost:8001/api/v1/auth/login \
  -H "Content-Type: application/x-www-form-urlencoded" \
  -d "username=admin&password=admin123"
```

---

## 🔧 Step 6: 导入更多数据（可选）

如果需要从旧数据库迁移数据：

### 6.1 导出旧数据库

```bash
# 导出旧数据库（不包含结构，只导出数据）
mysqldump -h 旧数据库地址 -u 用户名 -p \
  --no-create-info \
  --complete-insert \
  warehouse_test_data > old_data_backup.sql
```

### 6.2 导入到新数据库

```bash
mysql -h 新数据库地址 -u 用户名 -p 新数据库名 < old_data_backup.sql
```

---

## ✅ 操作检查清单

- [ ] 新数据库已创建
- [ ] `.env` 文件已更新 DATABASE_URL
- [ ] `.env.production` 文件已更新（如果需要）
- [ ] `complete_database_setup.sql` 已执行成功
- [ ] 所有 16 张表已创建
- [ ] 示例数据已插入
- [ ] 后端服务已重启
- [ ] API 接口测试通过
- [ ] 可以正常登录系统

---

## 🆘 常见问题

### Q1: 连接被拒绝 (Connection refused)

**原因**: 数据库不允许远程连接
**解决**:

1. 检查 RDS 白名单设置
2. 确认安全组规则允许 3306 端口

### Q2: 认证失败 (Access denied)

**原因**: 用户名/密码错误或权限不足
**解决**:

1. 确认用户名密码正确
2. 确认用户有该数据库的访问权限

### Q3: 表已存在 (Table already exists)

**原因**: SQL 脚本重复执行
**解决**: 这是正常的，`CREATE TABLE IF NOT EXISTS` 会跳过已存在的表

---

**最后更新**: 2026-02-02
