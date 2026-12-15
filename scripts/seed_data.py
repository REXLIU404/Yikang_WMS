"""
本地开发环境种子数据脚本

用法:
  cd /path/to/project
  source .venv/bin/activate
  PYTHONPATH=src/Backend python scripts/seed_data.py
"""

import sys
import os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src', 'Backend'))

from datetime import datetime, timedelta
import random

from app.core.database import Base, engine, SessionLocal
from app.core.security import get_password_hash
from app.models.user import User
from app.models.product import ProductCategory, Product
from app.models.inventory import Warehouse, Inventory, InventoryTransaction
from app.models.sales import Distributor, DeliveryPerson, SalesOrder
from app.models.wave import Wave
from app.models.shipment import Shipment
from app.models.notification import Notification
from app.models.activity_log import ActivityLog
from app.models.warehouse_config import WarehouseConfig
from app.models.report import Report, AIInsight


def seed():
    # 建表
    print("🔨 创建数据库表...")
    Base.metadata.create_all(bind=engine)
    print("✅ 数据库表已创建")

    db = SessionLocal()
    try:
        # 检查是否已有数据
        if db.query(User).first():
            print("⚠️  数据库已有数据，跳过。如需重新初始化请先清空数据库。")
            return

        # ============ 1. 用户 ============
        print("👤 创建用户...")
        users = [
            User(username="admin", email="admin@yikang.com", full_name="系统管理员",
                 hashed_password=get_password_hash("admin123"), role="admin", is_superuser=True),
            User(username="manager", email="manager@yikang.com", full_name="张伟",
                 hashed_password=get_password_hash("manager123"), role="manager"),
            User(username="staff1", email="staff1@yikang.com", full_name="王芳",
                 hashed_password=get_password_hash("staff123"), role="staff"),
            User(username="staff2", email="staff2@yikang.com", full_name="李明",
                 hashed_password=get_password_hash("staff123"), role="staff"),
            User(username="tester", email="tester@yikang.com", full_name="测试员",
                 hashed_password=get_password_hash("test123"), role="tester"),
        ]
        db.add_all(users)
        db.flush()

        # ============ 2. 产品分类 ============
        print("📂 创建产品分类...")
        categories = [
            ProductCategory(name="发动机", code="ENGINE", description="康明斯发动机整机"),
            ProductCategory(name="滤芯", code="FILTER", description="各类滤芯产品(机油滤、燃油滤、空气滤)"),
            ProductCategory(name="机油", code="OIL", description="发动机润滑油"),
            ProductCategory(name="涡轮增压器", code="TURBO", description="涡轮增压器及配件"),
            ProductCategory(name="喷油器", code="INJECTOR", description="燃油喷射系统部件"),
            ProductCategory(name="水泵", code="PUMP", description="冷却系统水泵"),
            ProductCategory(name="皮带", code="BELT", description="发动机皮带及张紧器"),
            ProductCategory(name="垫片", code="GASKET", description="密封垫片"),
        ]
        db.add_all(categories)
        db.flush()

        # ============ 3. 产品 ============
        print("📦 创建产品...")
        products_data = [
            # 发动机
            ("6BT5.9 发动机总成", "ENG-6BT59-001", "3903800", "6BT5.9", categories[0].id, 68000.00, 52000.00, "set"),
            ("ISF2.8 发动机总成", "ENG-ISF28-001", "5258744", "ISF2.8", categories[0].id, 42000.00, 32000.00, "set"),
            ("ISF3.8 发动机总成", "ENG-ISF38-001", "5307154", "ISF3.8", categories[0].id, 55000.00, 42000.00, "set"),
            ("4BT3.9 发动机总成", "ENG-4BT39-001", "3904400", "4BT3.9", categories[0].id, 38000.00, 29000.00, "set"),
            # 滤芯
            ("LF9009 机油滤清器", "FLT-LF9009", "3401544", "6BT5.9", categories[1].id, 85.00, 45.00, "pcs"),
            ("LF16352 机油滤清器", "FLT-LF16352", "5262313", "ISF2.8", categories[1].id, 65.00, 35.00, "pcs"),
            ("FF5052 燃油滤清器", "FLT-FF5052", "3315844", "6BT5.9", categories[1].id, 55.00, 28.00, "pcs"),
            ("FF5706 燃油滤清器", "FLT-FF5706", "5264870", "ISF2.8", categories[1].id, 48.00, 25.00, "pcs"),
            ("AF25708 空气滤清器", "FLT-AF25708", "AF25708", "多型号通用", categories[1].id, 120.00, 65.00, "pcs"),
            ("WF2076 水滤器", "FLT-WF2076", "3100308", "6BT5.9", categories[1].id, 38.00, 18.00, "pcs"),
            # 机油
            ("蓝至尊 CI-4 15W-40 18L", "OIL-CI4-15W40-18", "Oil-CI4-18", "通用", categories[2].id, 480.00, 320.00, "barrel"),
            ("金至尊 CK-4 5W-30 18L", "OIL-CK4-5W30-18", "Oil-CK4-18", "通用", categories[2].id, 680.00, 480.00, "barrel"),
            ("蓝至尊 CI-4 15W-40 4L", "OIL-CI4-15W40-4", "Oil-CI4-4", "通用", categories[2].id, 138.00, 88.00, "barrel"),
            # 涡轮增压器
            ("HX35 涡轮增压器", "TRB-HX35-001", "3802892", "6BT5.9", categories[3].id, 3200.00, 2200.00, "pcs"),
            ("HX30W 涡轮增压器", "TRB-HX30W-001", "3592015", "4BT3.9", categories[3].id, 2800.00, 1900.00, "pcs"),
            ("HX25W 涡轮增压器", "TRB-HX25W-001", "5326275", "ISF2.8", categories[3].id, 2500.00, 1700.00, "pcs"),
            # 喷油器
            ("DCEC 喷油器 6BT", "INJ-6BT-001", "3802682", "6BT5.9", categories[4].id, 450.00, 280.00, "pcs"),
            ("DCEC 喷油器 ISF2.8", "INJ-ISF28-001", "5258744-INJ", "ISF2.8", categories[4].id, 520.00, 340.00, "pcs"),
            # 水泵
            ("水泵总成 6BT", "PMP-6BT-001", "3802358", "6BT5.9", categories[5].id, 680.00, 420.00, "pcs"),
            ("水泵总成 ISF3.8", "PMP-ISF38-001", "5288908", "ISF3.8", categories[5].id, 580.00, 360.00, "pcs"),
            # 皮带
            ("多楔带 6PK2080", "BLT-6PK2080", "3911581", "6BT5.9", categories[6].id, 120.00, 65.00, "pcs"),
            ("多楔带 8PK1590", "BLT-8PK1590", "5259580", "ISF3.8", categories[6].id, 95.00, 50.00, "pcs"),
            # 垫片
            ("汽缸盖垫 6BT", "GSK-HEAD-6BT", "3283335", "6BT5.9", categories[7].id, 380.00, 220.00, "pcs"),
            ("油底壳垫片 6BT", "GSK-PAN-6BT", "3914352", "6BT5.9", categories[7].id, 95.00, 48.00, "pcs"),
            ("汽缸盖垫 ISF2.8", "GSK-HEAD-ISF28", "5257187", "ISF2.8", categories[7].id, 320.00, 180.00, "pcs"),
        ]

        products = []
        for name, sku, pn, eng, cat_id, price, cost, unit in products_data:
            p = Product(
                name=name, sku=sku, part_number=pn, engine_model=eng,
                category_id=cat_id, price=price, cost=cost, unit=unit,
                min_stock_level=random.randint(5, 20),
                description=f"{name} - 适用于康明斯 {eng} 发动机",
            )
            products.append(p)
        db.add_all(products)
        db.flush()

        # ============ 4. 仓库 ============
        print("🏭 创建仓库...")
        warehouses = [
            Warehouse(name="益康总仓", code="WH001",
                      location="吉隆坡 Cheras", capacity=5000.0, current_usage=2800.0,
                      manager_name="张伟", phone="012-3456789",
                      lat=3.0738, lng=101.7328),
            Warehouse(name="北部分仓", code="WH002",
                      location="槟城 Georgetown", capacity=2000.0, current_usage=1200.0,
                      manager_name="陈志明", phone="012-9876543",
                      lat=5.4141, lng=100.3288),
            Warehouse(name="南部分仓", code="WH003",
                      location="新山 Johor Bahru", capacity=3000.0, current_usage=1500.0,
                      manager_name="黄小华", phone="012-5551234",
                      lat=1.4927, lng=103.7414),
        ]
        db.add_all(warehouses)
        db.flush()

        # ============ 5. 库存 ============
        print("📊 创建库存记录...")
        inventories = []
        for prod in products:
            for wh in warehouses:
                qty = random.randint(0, 200)
                reserved = random.randint(0, min(qty, 20))
                loc_row = chr(65 + random.randint(0, 5))
                loc_shelf = str(random.randint(1, 10)).zfill(2)
                loc_pos = str(random.randint(1, 20)).zfill(2)
                inv = Inventory(
                    product_id=prod.id, warehouse_id=wh.id,
                    quantity=qty, reserved_quantity=reserved,
                    location_code=f"{loc_row}-{loc_shelf}-{loc_pos}",
                )
                inventories.append(inv)
        db.add_all(inventories)
        db.flush()

        # ============ 6. 库存交易 ============
        print("📝 创建库存交易记录...")
        now = datetime.utcnow()
        transactions = []
        for i in range(60):
            p = random.choice(products)
            wh = random.choice(warehouses)
            tx_type = random.choice(["IN", "IN", "IN", "OUT", "OUT", "ADJUST"])
            qty = random.randint(1, 50) if tx_type != "ADJUST" else random.randint(-10, 10)
            t = InventoryTransaction(
                product_id=p.id, warehouse_id=wh.id,
                transaction_type=tx_type, quantity=qty,
                user_id=random.choice(users[:3]).id,
                reference=f"TX-{(now - timedelta(days=random.randint(0, 30))).strftime('%Y%m%d')}-{i+1:03d}",
                notes=f"{'入库' if tx_type == 'IN' else '出库' if tx_type == 'OUT' else '调整'}操作",
                created_at=now - timedelta(days=random.randint(0, 30), hours=random.randint(0, 23)),
            )
            transactions.append(t)
        db.add_all(transactions)
        db.flush()

        # ============ 7. 经销商 ============
        print("🏢 创建经销商...")
        distributors = [
            Distributor(name="建兴机械设备有限公司", code="DIST001",
                        contact_person="刘建国", phone="012-8881234", email="liu@jianxing.com",
                        address="吉隆坡 Sri Petaling", region="雪隆区"),
            Distributor(name="顺达汽配贸易", code="DIST002",
                        contact_person="陈顺达", phone="012-7772345", email="chen@shunda.com",
                        address="巴生 Klang", region="雪隆区"),
            Distributor(name="北方机械工程", code="DIST003",
                        contact_person="赵北方", phone="04-2223344", email="zhao@northeng.com",
                        address="槟城 Butterworth", region="北部"),
            Distributor(name="南星重工", code="DIST004",
                        contact_person="黄星", phone="07-3334455", email="huang@nanxing.com",
                        address="新山 Tebrau", region="南部"),
            Distributor(name="东海柴机维修", code="DIST005",
                        contact_person="林东海", phone="09-4445566", email="lin@donghai.com",
                        address="关丹 Kuantan", region="东海岸"),
            Distributor(name="Borneo Diesel Sdn Bhd", code="DIST006",
                        contact_person="James Wong", phone="082-556677", email="james@borneodiesel.com",
                        address="古晋 Kuching", region="东马"),
        ]
        db.add_all(distributors)
        db.flush()

        # ============ 8. 送货员 ============
        print("🚚 创建送货员...")
        delivery_persons = [
            DeliveryPerson(name="阿里", phone="012-1112233", vehicle_number="WKL 1234", destination="雪隆区"),
            DeliveryPerson(name="阿明", phone="012-3334455", vehicle_number="PAF 5678", destination="槟城"),
            DeliveryPerson(name="小李", phone="012-5556677", vehicle_number="JHL 9012", destination="新山"),
            DeliveryPerson(name="大卫", phone="012-7778899", vehicle_number="QKK 3456", destination="东海岸"),
        ]
        db.add_all(delivery_persons)
        db.flush()

        # ============ 9. 销售订单 ============
        print("🛒 创建销售订单...")
        statuses = ["pending", "processing", "completed", "shipped"]
        orders = []
        for i in range(40):
            p = random.choice(products)
            d = random.choice(distributors)
            dp = random.choice(delivery_persons)
            qty = random.randint(1, 30)
            unit_price = p.price
            days_ago = random.randint(0, 60)
            order_date = now - timedelta(days=days_ago)
            status = random.choice(statuses)
            o = SalesOrder(
                order_code=f"SO-{order_date.strftime('%Y%m%d')}-{i+1:03d}",
                distributor_id=d.id,
                product_id=p.id,
                product_name=p.name,
                quantity=qty,
                unit_price=unit_price,
                total_value=round(qty * unit_price, 2),
                status=status,
                warehouse_id=random.choice(warehouses).id,
                delivery_person_id=dp.id,
                delivery_date=order_date + timedelta(days=random.randint(1, 7)),
                completed_at=(order_date + timedelta(days=random.randint(2, 5))) if status == "completed" else None,
                user_id=random.choice(users[:3]).id,
                order_date=order_date,
                delivery_address=d.address,
            )
            orders.append(o)
        db.add_all(orders)
        db.flush()

        # ============ 10. 波次 ============
        print("🌊 创建波次...")
        waves = [
            Wave(wave_code="WAVE-20260318-01", carrier="益康自有车队", region="雪隆区",
                 order_count=5, total_quantity=45, priority="normal", status="completed",
                 released_at=now - timedelta(days=3), completed_at=now - timedelta(days=2)),
            Wave(wave_code="WAVE-20260318-02", carrier="第三方物流", region="北部",
                 order_count=3, total_quantity=28, priority="urgent", status="processing",
                 released_at=now - timedelta(hours=6)),
            Wave(wave_code="WAVE-20260318-03", carrier="益康自有车队", region="南部",
                 order_count=4, total_quantity=32, priority="normal", status="pending"),
        ]
        db.add_all(waves)
        db.flush()

        # ============ 11. 运输单 ============
        print("🚛 创建运输单...")
        shipments = [
            Shipment(shipment_code="SHP-20260316-001",
                     delivery_person_id=delivery_persons[0].id,
                     origin_warehouse_id=warehouses[0].id,
                     origin_address="吉隆坡 Cheras 益康总仓",
                     destination_address="吉隆坡 Sri Petaling 建兴机械",
                     origin_lat=3.0738, origin_lng=101.7328,
                     destination_lat=3.0580, destination_lng=101.6870,
                     departure_time=now - timedelta(days=2),
                     estimated_arrival=now - timedelta(days=2, hours=-2),
                     actual_arrival=now - timedelta(days=2, hours=-3),
                     total_distance=15.5, eta_minutes=35, status="delivered"),
            Shipment(shipment_code="SHP-20260318-001",
                     delivery_person_id=delivery_persons[1].id,
                     origin_warehouse_id=warehouses[1].id,
                     origin_address="槟城 Georgetown 北部分仓",
                     destination_address="槟城 Butterworth 北方机械",
                     origin_lat=5.4141, origin_lng=100.3288,
                     destination_lat=5.3990, destination_lng=100.3739,
                     departure_time=now - timedelta(hours=3),
                     estimated_arrival=now + timedelta(hours=1),
                     total_distance=12.0, eta_minutes=25, status="in_transit"),
            Shipment(shipment_code="SHP-20260318-002",
                     delivery_person_id=delivery_persons[2].id,
                     origin_warehouse_id=warehouses[2].id,
                     origin_address="新山 Johor Bahru 南部分仓",
                     destination_address="新山 Tebrau 南星重工",
                     total_distance=8.5, eta_minutes=20, status="planned"),
        ]
        db.add_all(shipments)
        db.flush()

        # ============ 12. 通知 ============
        print("🔔 创建通知...")
        notifs = [
            Notification(user_id=users[0].id, title="低库存预警",
                         message="LF9009 机油滤清器库存不足，当前库存低于安全线", notification_type="inventory_alert",
                         priority="high", reference_type="product", reference_id=products[4].id, action_url="/inventory"),
            Notification(user_id=users[0].id, title="新订单提醒",
                         message="建兴机械下了一笔新订单，订单金额 RM 12,500", notification_type="order",
                         priority="normal", reference_type="order", action_url="/orders"),
            Notification(user_id=users[1].id, title="运输完成",
                         message="运输单 SHP-20260316-001 已送达", notification_type="order",
                         priority="normal", reference_type="shipment", action_url="/shipments"),
            Notification(user_id=users[0].id, title="系统更新",
                         message="系统已完成每日库存盘点，共发现3处差异", notification_type="system",
                         priority="normal"),
            Notification(user_id=users[1].id, title="库存盘点提醒",
                         message="北部分仓本月库存盘点即将到期，请安排人员执行盘点", notification_type="inventory_alert",
                         priority="high", action_url="/inventory-management"),
        ]
        db.add_all(notifs)
        db.flush()

        # ============ 13. 活动日志 ============
        print("📋 创建活动日志...")
        activities = [
            ActivityLog(activity_type="inventory", action="入库", item_name="LF9009 机油滤清器 x50",
                        user_id=users[1].id, created_at=now - timedelta(hours=1)),
            ActivityLog(activity_type="order", action="创建订单", item_name="SO-20260318-001",
                        user_id=users[1].id, created_at=now - timedelta(hours=2)),
            ActivityLog(activity_type="inventory", action="出库", item_name="HX35 涡轮增压器 x2",
                        user_id=users[2].id, created_at=now - timedelta(hours=3)),
            ActivityLog(activity_type="product", action="更新产品", item_name="6BT5.9 发动机总成 价格调整",
                        user_id=users[0].id, created_at=now - timedelta(hours=5)),
            ActivityLog(activity_type="alert", action="低库存警报", item_name="FF5052 燃油滤清器",
                        user_id=users[0].id, created_at=now - timedelta(hours=8)),
            ActivityLog(activity_type="order", action="完成订单", item_name="SO-20260315-012",
                        user_id=users[1].id, created_at=now - timedelta(days=1)),
            ActivityLog(activity_type="inventory", action="调拨", item_name="蓝至尊 CI-4 15W-40 x20 → 北部分仓",
                        user_id=users[1].id, created_at=now - timedelta(days=1, hours=5)),
            ActivityLog(activity_type="order", action="发货", item_name="SHP-20260316-001 → 建兴机械",
                        user_id=users[2].id, created_at=now - timedelta(days=2)),
        ]
        db.add_all(activities)

        # ============ 14. 仓库配置 ============
        print("⚙️  创建仓库配置...")
        config = WarehouseConfig(
            warehouse_name="益康物流总仓",
            location="吉隆坡 Cheras",
            timezone="Asia/Kuala_Lumpur",
            temperature_unit="celsius",
            low_stock_threshold=10,
        )
        db.add(config)

        db.commit()
        print("\n✅ 种子数据初始化完成！")
        print("=" * 50)
        print(f"  👤 用户: {len(users)} 个")
        print(f"  📂 分类: {len(categories)} 个")
        print(f"  📦 产品: {len(products)} 个")
        print(f"  🏭 仓库: {len(warehouses)} 个")
        print(f"  📊 库存: {len(inventories)} 条")
        print(f"  📝 交易: {len(transactions)} 条")
        print(f"  🏢 经销商: {len(distributors)} 个")
        print(f"  🚚 送货员: {len(delivery_persons)} 个")
        print(f"  🛒 订单: {len(orders)} 个")
        print(f"  🌊 波次: {len(waves)} 个")
        print(f"  🚛 运输单: {len(shipments)} 个")
        print(f"  🔔 通知: {len(notifs)} 条")
        print(f"  📋 活动: {len(activities)} 条")
        print("=" * 50)
        print("\n📌 测试账号:")
        print("  管理员: admin / admin123")
        print("  经 理: manager / manager123")
        print("  员 工: staff1 / staff123")
        print("  测 试: tester / test123")

    except Exception as e:
        db.rollback()
        print(f"❌ 错误: {e}")
        raise
    finally:
        db.close()


if __name__ == "__main__":
    seed()
