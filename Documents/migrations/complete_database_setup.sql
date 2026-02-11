-- ============================================================
-- Yikang WMS 仓库管理系统 - 完整数据库创建脚本
-- 创建日期: 2026-02-02
-- 数据库类型: MySQL 8.0+
-- ============================================================

-- 设置字符集
SET NAMES utf8mb4;
SET CHARACTER SET utf8mb4;

-- 创建数据库（如果不存在）
-- CREATE DATABASE IF NOT EXISTS yikang_wms CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
-- USE yikang_wms;

-- ============================================================
-- 第一部分：创建基础表（无外键依赖）
-- ============================================================

-- 1. 用户表
CREATE TABLE IF NOT EXISTS users (
    id INT AUTO_INCREMENT PRIMARY KEY,
    username VARCHAR(50) NOT NULL UNIQUE,
    email VARCHAR(100) NOT NULL UNIQUE,
    phone VARCHAR(20),
    full_name VARCHAR(100),
    hashed_password VARCHAR(255) NOT NULL,
    role VARCHAR(20) DEFAULT 'staff' COMMENT 'staff, manager, admin, tester',
    avatar_url VARCHAR(255),
    language VARCHAR(10) DEFAULT 'zh-CN',
    is_active BOOLEAN DEFAULT TRUE,
    is_superuser BOOLEAN DEFAULT FALSE,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    INDEX idx_users_username (username),
    INDEX idx_users_email (email)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='用户表';

-- 2. 产品分类表
CREATE TABLE IF NOT EXISTS product_categories (
    id INT AUTO_INCREMENT PRIMARY KEY,
    name VARCHAR(100) NOT NULL UNIQUE,
    code VARCHAR(50) UNIQUE,
    description TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_categories_name (name),
    INDEX idx_categories_code (code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='产品分类表';

-- 3. 仓库表
CREATE TABLE IF NOT EXISTS warehouses (
    id INT AUTO_INCREMENT PRIMARY KEY,
    name VARCHAR(100) NOT NULL,
    code VARCHAR(50) UNIQUE,
    location VARCHAR(255),
    capacity DECIMAL(12,2) COMMENT '总容量（立方米）',
    current_usage DECIMAL(12,2) DEFAULT 0.00 COMMENT '当前使用量',
    manager_name VARCHAR(100),
    phone VARCHAR(20),
    lat DECIMAL(10,7) COMMENT '纬度（高德地图坐标）',
    lng DECIMAL(10,7) COMMENT '经度（高德地图坐标）',
    is_active BOOLEAN DEFAULT TRUE,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_warehouses_name (name),
    INDEX idx_warehouses_code (code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='仓库表';

-- 4. 经销商表
CREATE TABLE IF NOT EXISTS distributors (
    id INT AUTO_INCREMENT PRIMARY KEY,
    name VARCHAR(200) NOT NULL UNIQUE,
    code VARCHAR(50) UNIQUE,
    contact_person VARCHAR(100) NOT NULL,
    phone VARCHAR(20) NOT NULL,
    email VARCHAR(100),
    address VARCHAR(255),
    region VARCHAR(100) NOT NULL,
    credit_limit DECIMAL(12,2) DEFAULT 0.00,
    is_active BOOLEAN DEFAULT TRUE,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    INDEX idx_distributors_name (name),
    INDEX idx_distributors_code (code),
    INDEX idx_distributors_region (region)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='经销商表';

-- 5. 交付人表
CREATE TABLE IF NOT EXISTS delivery_persons (
    id INT AUTO_INCREMENT PRIMARY KEY,
    name VARCHAR(100) NOT NULL COMMENT '交付人姓名',
    phone VARCHAR(20) NOT NULL COMMENT '电话号码',
    email VARCHAR(100) COMMENT '邮箱',
    vehicle_number VARCHAR(50) COMMENT '车牌号',
    destination VARCHAR(255) COMMENT '常用目的地',
    is_active BOOLEAN DEFAULT TRUE COMMENT '是否活跃',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_delivery_persons_name (name),
    INDEX idx_delivery_persons_phone (phone)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='交付人信息表';

-- 6. 仓库配置表
CREATE TABLE IF NOT EXISTS warehouse_config (
    id INT AUTO_INCREMENT PRIMARY KEY,
    warehouse_name VARCHAR(100) DEFAULT '主仓库',
    location VARCHAR(255) DEFAULT '未设置',
    timezone VARCHAR(50) DEFAULT 'Asia/Shanghai',
    temperature_unit VARCHAR(20) DEFAULT 'celsius' COMMENT 'celsius/fahrenheit',
    low_stock_threshold INT DEFAULT 10,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='仓库配置表';

-- ============================================================
-- 第二部分：创建依赖表（有外键依赖）
-- ============================================================

-- 7. 产品表
CREATE TABLE IF NOT EXISTS products (
    id INT AUTO_INCREMENT PRIMARY KEY,
    name VARCHAR(200) NOT NULL,
    sku VARCHAR(100) NOT NULL UNIQUE,
    part_number VARCHAR(100) UNIQUE COMMENT 'Cummins零件号',
    engine_model VARCHAR(50) COMMENT '适用发动机型号',
    manufacturer VARCHAR(100) DEFAULT 'Cummins',
    description TEXT,
    category_id INT,
    price DECIMAL(12,2) NOT NULL,
    cost DECIMAL(12,2),
    unit VARCHAR(20) DEFAULT 'pcs' COMMENT 'pcs=件, box=箱, liter=升',
    image_url VARCHAR(255),
    min_stock_level INT DEFAULT 10 COMMENT '最低库存预警',
    is_active BOOLEAN DEFAULT TRUE,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    FOREIGN KEY (category_id) REFERENCES product_categories(id) ON DELETE SET NULL,
    INDEX idx_products_name (name),
    INDEX idx_products_sku (sku),
    INDEX idx_products_part_number (part_number),
    INDEX idx_products_engine_model (engine_model),
    INDEX idx_products_category (category_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='产品表';

-- 8. 库存表
CREATE TABLE IF NOT EXISTS inventories (
    id INT AUTO_INCREMENT PRIMARY KEY,
    product_id INT NOT NULL,
    warehouse_id INT NOT NULL,
    quantity INT DEFAULT 0,
    reserved_quantity INT DEFAULT 0 COMMENT '预留数量',
    location_code VARCHAR(50) COMMENT '货位编号，如 A-01-03',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE,
    FOREIGN KEY (warehouse_id) REFERENCES warehouses(id) ON DELETE CASCADE,
    UNIQUE INDEX idx_inventory_product_warehouse (product_id, warehouse_id),
    INDEX idx_inventories_quantity (quantity),
    INDEX idx_inventories_location (location_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='库存表';

-- 9. 库存交易表
CREATE TABLE IF NOT EXISTS inventory_transactions (
    id INT AUTO_INCREMENT PRIMARY KEY,
    product_id INT NOT NULL,
    warehouse_id INT NOT NULL,
    transaction_type VARCHAR(20) NOT NULL COMMENT 'IN, OUT, ADJUST, TRANSFER',
    quantity INT NOT NULL,
    user_id INT,
    reference VARCHAR(100) COMMENT '参考单号',
    notes TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE,
    FOREIGN KEY (warehouse_id) REFERENCES warehouses(id) ON DELETE CASCADE,
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE SET NULL,
    INDEX idx_transactions_product (product_id),
    INDEX idx_transactions_warehouse (warehouse_id),
    INDEX idx_transactions_type (transaction_type),
    INDEX idx_transactions_created (created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='库存交易表';

-- 10. 活动日志表
CREATE TABLE IF NOT EXISTS activity_logs (
    id INT AUTO_INCREMENT PRIMARY KEY,
    activity_type VARCHAR(20) NOT NULL COMMENT 'inventory, order, product, alert',
    action VARCHAR(100) NOT NULL,
    item_name VARCHAR(200) NOT NULL,
    user_id INT,
    reference_id INT,
    reference_type VARCHAR(50),
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE SET NULL,
    INDEX idx_activity_type (activity_type),
    INDEX idx_activity_created (created_at),
    INDEX idx_activity_user (user_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='活动日志表';

-- 11. 通知表
CREATE TABLE IF NOT EXISTS notifications (
    id INT AUTO_INCREMENT PRIMARY KEY,
    user_id INT NOT NULL,
    title VARCHAR(200) NOT NULL,
    message TEXT NOT NULL,
    notification_type VARCHAR(50) NOT NULL COMMENT 'system, inventory_alert, order, approval, message, product, alert',
    priority VARCHAR(20) DEFAULT 'normal' COMMENT 'low, normal, high, urgent',
    reference_id INT,
    reference_type VARCHAR(50),
    action_url VARCHAR(255),
    is_read BOOLEAN DEFAULT FALSE,
    is_deleted BOOLEAN DEFAULT FALSE,
    read_at DATETIME,
    sender_id INT,
    expire_at DATETIME,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
    FOREIGN KEY (sender_id) REFERENCES users(id) ON DELETE SET NULL,
    INDEX idx_notifications_user (user_id),
    INDEX idx_notifications_type (notification_type),
    INDEX idx_notifications_priority (priority),
    INDEX idx_notifications_is_read (is_read),
    INDEX idx_notifications_is_deleted (is_deleted),
    INDEX idx_notifications_created (created_at),
    INDEX idx_notifications_expire (expire_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='通知表';

-- 12. 波次表
CREATE TABLE IF NOT EXISTS waves (
    id INT AUTO_INCREMENT PRIMARY KEY,
    wave_code VARCHAR(50) NOT NULL UNIQUE,
    carrier VARCHAR(100),
    region VARCHAR(100),
    warehouse_id INT,
    order_count INT DEFAULT 0,
    total_quantity INT DEFAULT 0,
    priority ENUM('normal', 'urgent') DEFAULT 'normal',
    status ENUM('pending', 'processing', 'completed', 'cancelled') DEFAULT 'pending',
    notes TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    released_at DATETIME,
    completed_at DATETIME,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    FOREIGN KEY (warehouse_id) REFERENCES warehouses(id) ON DELETE SET NULL,
    INDEX idx_waves_code (wave_code),
    INDEX idx_waves_status (status),
    INDEX idx_waves_created (created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='波次表';

-- 13. 运输单表
CREATE TABLE IF NOT EXISTS shipments (
    id INT AUTO_INCREMENT PRIMARY KEY,
    shipment_code VARCHAR(50) NOT NULL UNIQUE,
    delivery_person_id INT,
    origin_warehouse_id INT NOT NULL,
    origin_address VARCHAR(500),
    origin_lat DECIMAL(10, 7),
    origin_lng DECIMAL(10, 7),
    destination_address VARCHAR(500) NOT NULL,
    destination_lat DECIMAL(10, 7),
    destination_lng DECIMAL(10, 7),
    departure_time DATETIME,
    estimated_arrival DATETIME,
    actual_arrival DATETIME,
    total_distance DECIMAL(10, 2) COMMENT '总距离(km)',
    eta_minutes INT COMMENT '预计时长(分钟)',
    status ENUM('planned', 'loading', 'in_transit', 'delivered', 'cancelled') DEFAULT 'planned',
    notes TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    FOREIGN KEY (delivery_person_id) REFERENCES delivery_persons(id) ON DELETE SET NULL,
    FOREIGN KEY (origin_warehouse_id) REFERENCES warehouses(id) ON DELETE RESTRICT,
    INDEX idx_shipments_code (shipment_code),
    INDEX idx_shipments_status (status),
    INDEX idx_shipments_created (created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='运输单表';

-- 14. 销售订单表
CREATE TABLE IF NOT EXISTS sales_orders (
    id INT AUTO_INCREMENT PRIMARY KEY,
    order_code VARCHAR(50) NOT NULL UNIQUE,
    distributor_id INT NOT NULL,
    product_id INT NOT NULL,
    product_name VARCHAR(200) NOT NULL,
    quantity INT NOT NULL,
    unit_price DECIMAL(12,2) NOT NULL,
    total_value DECIMAL(12,2) NOT NULL,
    status VARCHAR(20) DEFAULT 'pending' COMMENT 'pending, processing, shipped, in_transit, completed, cancelled',
    warehouse_id INT,
    delivery_person_id INT,
    delivery_date DATETIME,
    completed_at DATETIME,
    user_id INT,
    notes TEXT,
    wave_id INT,
    shipment_id INT,
    delivery_address VARCHAR(500),
    delivery_lat DECIMAL(10, 7),
    delivery_lng DECIMAL(10, 7),
    order_date DATETIME NOT NULL,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    FOREIGN KEY (distributor_id) REFERENCES distributors(id) ON DELETE RESTRICT,
    FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE RESTRICT,
    FOREIGN KEY (warehouse_id) REFERENCES warehouses(id) ON DELETE SET NULL,
    FOREIGN KEY (delivery_person_id) REFERENCES delivery_persons(id) ON DELETE SET NULL,
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE SET NULL,
    FOREIGN KEY (wave_id) REFERENCES waves(id) ON DELETE SET NULL,
    FOREIGN KEY (shipment_id) REFERENCES shipments(id) ON DELETE SET NULL,
    INDEX idx_orders_code (order_code),
    INDEX idx_orders_distributor (distributor_id),
    INDEX idx_orders_status (status),
    INDEX idx_orders_order_date (order_date),
    INDEX idx_orders_wave (wave_id),
    INDEX idx_orders_shipment (shipment_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='销售订单表';

-- 15. 报告表
CREATE TABLE IF NOT EXISTS reports (
    id INT AUTO_INCREMENT PRIMARY KEY,
    user_id INT NOT NULL,
    title VARCHAR(200) NOT NULL,
    query TEXT NOT NULL,
    content TEXT,
    summary TEXT,
    status ENUM('generating', 'completed', 'failed') DEFAULT 'generating',
    error_message TEXT,
    is_starred BOOLEAN DEFAULT FALSE,
    is_deleted BOOLEAN DEFAULT FALSE,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    completed_at DATETIME,
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
    INDEX idx_reports_user (user_id),
    INDEX idx_reports_created (created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='AI报告表';

-- 16. AI 洞察表
CREATE TABLE IF NOT EXISTS ai_insights (
    id INT AUTO_INCREMENT PRIMARY KEY,
    user_id INT,
    type ENUM('suggestion', 'trend', 'warning') NOT NULL,
    priority ENUM('high', 'medium', 'low') DEFAULT 'medium',
    title VARCHAR(200) NOT NULL,
    message TEXT NOT NULL,
    related_product_id INT,
    related_warehouse_id INT,
    is_handled BOOLEAN DEFAULT FALSE,
    handled_at DATETIME,
    handled_by INT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    expires_at DATETIME,
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE SET NULL,
    FOREIGN KEY (related_product_id) REFERENCES products(id) ON DELETE SET NULL,
    FOREIGN KEY (related_warehouse_id) REFERENCES warehouses(id) ON DELETE SET NULL,
    FOREIGN KEY (handled_by) REFERENCES users(id) ON DELETE SET NULL,
    INDEX idx_insights_user (user_id),
    INDEX idx_insights_is_handled (is_handled),
    INDEX idx_insights_created (created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='AI洞察表';

-- ============================================================
-- 第三部分：插入初始数据
-- ============================================================

-- 插入默认管理员用户 (密码: admin123)
INSERT INTO users (username, email, phone, full_name, hashed_password, role, is_active, is_superuser) VALUES
('admin', 'admin@yikang.com', '13800138000', '系统管理员', '$2b$12$LQv3c1yqBWVHxkd0LHAkCOYz6TtxMQJqhN8/X4.rABAOz8iJ9H.pK', 'admin', TRUE, TRUE),
('manager', 'manager@yikang.com', '13800138001', '仓库管理员', '$2b$12$LQv3c1yqBWVHxkd0LHAkCOYz6TtxMQJqhN8/X4.rABAOz8iJ9H.pK', 'manager', TRUE, FALSE),
('staff', 'staff@yikang.com', '13800138002', '普通员工', '$2b$12$LQv3c1yqBWVHxkd0LHAkCOYz6TtxMQJqhN8/X4.rABAOz8iJ9H.pK', 'staff', TRUE, FALSE)
ON DUPLICATE KEY UPDATE username=username;

-- 插入产品分类
INSERT INTO product_categories (name, code, description) VALUES
('发动机', 'ENGINE', 'Cummins 系列发动机'),
('零配件', 'PARTS', '发动机配件、维修零件'),
('机油', 'OIL', 'Cummins 原装机油'),
('滤芯', 'FILTER', '各类滤芯产品'),
('传感器', 'SENSOR', '电子传感器')
ON DUPLICATE KEY UPDATE name=name;

-- 插入仓库
INSERT INTO warehouses (name, code, location, capacity, current_usage, manager_name, phone, lat, lng, is_active) VALUES
('成都总仓', 'WH-CD-001', '四川省成都市龙泉驿区经济技术开发区', 10000.00, 3500.00, '张伟', '028-88888888', 30.5672, 104.0654, TRUE),
('重庆分仓', 'WH-CQ-001', '重庆市渝北区回兴街道', 5000.00, 2000.00, '李强', '023-66666666', 29.5647, 106.5321, TRUE),
('昆明分仓', 'WH-KM-001', '云南省昆明市官渡区巫家坝', 3000.00, 1200.00, '王芳', '0871-55555555', 24.8801, 102.8329, TRUE)
ON DUPLICATE KEY UPDATE name=name;

-- 插入经销商
INSERT INTO distributors (name, code, contact_person, phone, email, address, region, credit_limit, is_active) VALUES
('成都康明斯服务站', 'DIST-CD-001', '陈经理', '13512345678', 'chen@example.com', '成都市金牛区解放路123号', '四川', 500000.00, TRUE),
('重庆动力配件有限公司', 'DIST-CQ-001', '刘总', '13612345678', 'liu@example.com', '重庆市江北区观音桥步行街88号', '重庆', 300000.00, TRUE),
('昆明运输设备公司', 'DIST-KM-001', '杨经理', '13712345678', 'yang@example.com', '昆明市盘龙区北辰大道66号', '云南', 200000.00, TRUE),
('贵阳机械设备商行', 'DIST-GY-001', '赵老板', '13812345678', 'zhao@example.com', '贵阳市云岩区延安西路99号', '贵州', 150000.00, TRUE)
ON DUPLICATE KEY UPDATE name=name;

-- 插入交付人
INSERT INTO delivery_persons (name, phone, email, vehicle_number, destination, is_active) VALUES
('张师傅', '13900001111', 'zhang@driver.com', '川A12345', '成都市区', TRUE),
('李师傅', '13900002222', 'li@driver.com', '川A67890', '绵阳/德阳', TRUE),
('王师傅', '13900003333', 'wang@driver.com', '渝A11111', '重庆市区', TRUE),
('赵师傅', '13900004444', 'zhao@driver.com', '云A22222', '昆明市区', TRUE)
ON DUPLICATE KEY UPDATE name=name;

-- 插入产品
INSERT INTO products (name, sku, part_number, engine_model, manufacturer, description, category_id, price, cost, unit, min_stock_level, is_active) VALUES
('Cummins 6BT5.9 发动机总成', 'SKU-ENGINE-001', '4061226', '6BT5.9', 'Cummins', '全新康明斯6BT5.9柴油发动机总成，适用于中型货车', 1, 85000.00, 65000.00, '台', 2, TRUE),
('Cummins QSB6.7 发动机总成', 'SKU-ENGINE-002', '4945352', 'QSB6.7', 'Cummins', '康明斯QSB6.7电控发动机，功率230马力', 1, 120000.00, 95000.00, '台', 1, TRUE),
('活塞组件', 'SKU-PARTS-001', '3803682', '6BT5.9', 'Cummins', '6BT5.9发动机活塞组件套装', 2, 2800.00, 2100.00, 'pcs', 10, TRUE),
('缸套组件', 'SKU-PARTS-002', '3904167', '6BT5.9', 'Cummins', '6BT5.9发动机缸套组件', 2, 1500.00, 1100.00, 'pcs', 15, TRUE),
('曲轴', 'SKU-PARTS-003', '3907803', '6BT5.9', 'Cummins', '6BT5.9发动机曲轴', 2, 8500.00, 6500.00, 'pcs', 3, TRUE),
('原装机油 15W-40', 'SKU-OIL-001', 'OIL-1540-200L', '通用', 'Cummins', '康明斯原装机油 15W-40 200升桶装', 3, 3500.00, 2800.00, '桶', 20, TRUE),
('机油滤芯', 'SKU-FILTER-001', 'LF3349', '6BT5.9', 'Fleetguard', '弗列加机油滤芯 LF3349', 4, 85.00, 55.00, 'pcs', 50, TRUE),
('燃油滤芯', 'SKU-FILTER-002', 'FF5052', '6BT5.9', 'Fleetguard', '弗列加燃油滤芯 FF5052', 4, 75.00, 48.00, 'pcs', 50, TRUE),
('空气滤芯', 'SKU-FILTER-003', 'AF25139', '6BT5.9', 'Fleetguard', '弗列加空气滤芯 AF25139', 4, 180.00, 120.00, 'pcs', 30, TRUE),
('水温传感器', 'SKU-SENSOR-001', '4954905', '6BT5.9', 'Cummins', 'ECU水温传感器', 5, 350.00, 220.00, 'pcs', 20, TRUE),
('进气压力传感器', 'SKU-SENSOR-002', '4921322', 'ISF2.8', 'Cummins', 'ISF进气压力传感器', 5, 450.00, 300.00, 'pcs', 15, TRUE)
ON DUPLICATE KEY UPDATE sku=sku;

-- 插入库存
INSERT INTO inventories (product_id, warehouse_id, quantity, reserved_quantity, location_code) VALUES
(1, 1, 5, 1, 'A-01-01'),
(2, 1, 3, 0, 'A-01-02'),
(3, 1, 50, 5, 'B-01-01'),
(4, 1, 80, 10, 'B-01-02'),
(5, 1, 8, 2, 'A-02-01'),
(6, 1, 25, 3, 'C-01-01'),
(7, 1, 200, 20, 'D-01-01'),
(8, 1, 180, 15, 'D-01-02'),
(9, 1, 100, 10, 'D-02-01'),
(10, 1, 60, 5, 'E-01-01'),
(11, 1, 45, 3, 'E-01-02'),
(3, 2, 30, 0, 'A-01-01'),
(6, 2, 15, 2, 'B-01-01'),
(7, 2, 100, 10, 'C-01-01'),
(8, 2, 80, 5, 'C-01-02'),
(3, 3, 20, 0, 'A-01-01'),
(7, 3, 60, 5, 'B-01-01')
ON DUPLICATE KEY UPDATE quantity=VALUES(quantity);

-- 插入仓库配置
INSERT INTO warehouse_config (warehouse_name, location, timezone, temperature_unit, low_stock_threshold) VALUES
('益康仓库管理系统', '四川省成都市', 'Asia/Shanghai', 'celsius', 10)
ON DUPLICATE KEY UPDATE warehouse_name=warehouse_name;

-- 插入示例销售订单
INSERT INTO sales_orders (order_code, distributor_id, product_id, product_name, quantity, unit_price, total_value, status, warehouse_id, order_date, notes) VALUES
('SO-20260201-0001', 1, 7, '机油滤芯', 50, 85.00, 4250.00, 'pending', 1, '2026-02-01 09:00:00', '常规补货订单'),
('SO-20260201-0002', 2, 3, '活塞组件', 10, 2800.00, 28000.00, 'processing', 1, '2026-02-01 10:30:00', '紧急维修订单'),
('SO-20260201-0003', 3, 6, '原装机油 15W-40', 5, 3500.00, 17500.00, 'shipped', 1, '2026-02-01 14:00:00', '定期采购'),
('SO-20260130-0001', 1, 1, 'Cummins 6BT5.9 发动机总成', 1, 85000.00, 85000.00, 'completed', 1, '2026-01-30 11:00:00', '大客户订单')
ON DUPLICATE KEY UPDATE order_code=order_code;

-- 插入活动日志
INSERT INTO activity_logs (activity_type, action, item_name, user_id, reference_id, reference_type) VALUES
('order', '创建订单', '订单 SO-20260201-0001', 1, 1, 'sales_order'),
('inventory', '入库', 'Cummins 6BT5.9 发动机总成 x 2', 1, 1, 'product'),
('order', '订单发货', '订单 SO-20260201-0003', 2, 3, 'sales_order'),
('alert', '低库存预警', 'Cummins QSB6.7 发动机总成', NULL, 2, 'product');

-- ============================================================
-- 完成
-- ============================================================

SELECT '数据库创建完成！' as message;
SELECT CONCAT('共创建 ', (SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = DATABASE()), ' 张表') as table_count;
