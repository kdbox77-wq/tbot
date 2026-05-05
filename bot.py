import os
import certifi

# ⚠️ Указываем grpcio использовать наш обновлённый bundle с сертификатами Минцифры
os.environ["GRPC_DEFAULT_SSL_ROOTS_FILE_PATH"] = certifi.where()
# ⚠️ ТОЛЬКО ДЛЯ ЛОКАЛЬНЫХ ТЕСТОВ В ПЕСОЧНИЦЕ ⚠️
import os, ssl, sys
# Отключаем проверку SSL на уровне процесса
os.environ["PYTHONHTTPSVERIFY"] = "0"
os.environ["GRPC_DEFAULT_SSL_ROOTS_FILE_PATH"] = ""
os.environ["GRPC_SSL_CIPHER_SUITES"] = "HIGH"
ssl._create_default_https_context = ssl._create_unverified_context
# ⚠️ КОНЕЦ БЛОКА ОТКЛЮЧЕНИЯ ⚠️

import asyncio
import logging
from pathlib import Path
from dotenv import load_dotenv
# ... остальные импорты ниже
# Загружаем .env и логгер
load_dotenv(dotenv_path=Path(__file__).parent / ".env")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

# === ИМПОРТЫ SDK T-TECH ===
from t_tech.invest import AsyncClient
from t_tech.invest.schemas import (
    OrderDirection, OrderType, PostOrderRequest,
    PortfolioRequest, SubscribeLastPriceRequest, SubscriptionInterval
)
# === НАСТРОЙКИ ===
TRAIL_PERCENT = 1.5  # Отступ трейла в %
RISK_PERCENT = 3.0  # Макс. нагрузка на депозит в %
TICKER = "SBER"  # Тикер для торговли

# Читаем токен и ЖЁСТКО удаляем все скрытые пробелы/переносы строк
TINKOFF_TOKEN = os.getenv("TINKOFF_INVEST_TOKEN", "").strip()
if not TINKOFF_TOKEN:
    raise ValueError(
        "❌ Добавьте TINKOFF_INVEST_TOKEN в файл .env (без пробелов и кавычек)"
    )


# === УТИЛИТЫ ===
def quotation_to_float(q) -> float:
    """Конвертирует Quotation (units + nano) в float"""
    if q is None:
        return 0.0
    units = getattr(q, "units", 0) or 0
    nano = getattr(q, "nano", 0) or 0
    return float(units) + float(nano) / 1_000_000_000


# === КЛАСС БОТА ===
class TradingBot:
    def __init__(self, client):
        self.client = client
        self.state = "IDLE"
        self.uid = ""
        self.lot_size = 1
        self.max_p = self.min_p = self.trail_p = 0.0
        self.lots = 0
        self.account_id = ""
        self.cooldown = False

    async def init(self):
        # Универсальный поиск счетов (под разные версии SDK)
        try:
            accs = await self.client.users.get_accounts()
        except AttributeError:
            try:
                accs = await self.client.sandbox.get_accounts()
            except AttributeError:
                accs = await self.client.accounts.get_accounts()

        if not accs.accounts:
            raise RuntimeError(
                "Нет доступных счетов. Создайте тестовый счёт в песочнице Т-Банка."
            )
        self.account_id = accs.accounts[0].id
        logger.info(f"🔑 Счёт: {self.account_id}")

        insts = await self.client.instruments.find_instrument(query=TICKER)
        if not insts.instruments:
            raise ValueError(f"❌ Тикер {TICKER} не найден")
        inst = insts.instruments[0]
        self.uid, self.lot_size = inst.uid, inst.lot
        logger.info(f"📊 {inst.name} | Лот: {self.lot_size} | UID: {self.uid}")

        port = await self.client.operations.get_portfolio(
            PortfolioRequest(account_id=self.account_id)
        )
        bal = quotation_to_float(port.total_amount_currency)
        logger.info(f"💰 Баланс: {bal:.2f} {port.total_amount_currency.currency}")

    def calc_trail(self, direction: str, price: float):
        """Обновляет уровень трейлинг-стопа"""
        if direction == "LONG":
            self.max_p = max(self.max_p, price)
            self.trail_p = self.max_p * (1 - TRAIL_PERCENT / 100)
        else:
            self.min_p = min(self.min_p, price)
            self.trail_p = self.min_p * (1 + TRAIL_PERCENT / 100)

    async def calc_allowed_lots(self, price: float) -> int:
        """Считает лоты с учётом ограничения риска"""
        port = await self.client.operations.get_portfolio(
            PortfolioRequest(account_id=self.account_id)
        )
        balance = quotation_to_float(port.total_amount_currency)
        max_val = balance * (RISK_PERCENT / 100)
        price_per_lot = price * self.lot_size
        return max(1, int(max_val / price_per_lot)) if price_per_lot > 0 else 0

    async def open_position(self, direction: str):
        """Открывает позицию с контролем риска"""
        if self.cooldown:
            return
        self.cooldown = True
        try:
            last = await self.client.market_data.get_last_prices(
                instrument_id=[self.uid]
            )
            if not last.last_prices:
                self.cooldown = False
                return
            price = quotation_to_float(last.last_prices[0].price)

            lots = await self.calc_allowed_lots(price)
            if lots < 1:
                logger.warning("⚠️ Недостаточно средств под заданный риск")
                self.cooldown = False
                return

            dir_enum = (
                OrderDirection.BUY if direction == "LONG" else OrderDirection.SELL
            )
            await self.client.orders.post_order(
                PostOrderRequest(
                    instrument_id=self.uid,
                    quantity=lots,
                    direction=dir_enum,
                    order_type=OrderType.MARKET_TYPE,
                    account_id=self.account_id,
                )
            )
            self.lots, self.state = lots, direction
            self.max_p = self.min_p = price
            self.calc_trail(direction, price)
            logger.info(
                f"✅ {direction} | {lots} лот(ов) @ {price:.2f} | Трейл: {self.trail_p:.2f}"
            )
        except Exception as e:
            logger.error(f"❌ Ошибка открытия: {e}")
        finally:
            self.cooldown = False

    async def close_and_reverse(self, trigger_price: float):
        """Закрывает текущую позицию и открывает противоположную"""
        if self.cooldown:
            return
        self.cooldown = True
        try:
            close_dir = (
                OrderDirection.SELL if self.state == "LONG" else OrderDirection.BUY
            )
            await self.client.orders.post_order(
                PostOrderRequest(
                    instrument_id=self.uid,
                    quantity=self.lots,
                    direction=close_dir,
                    order_type=OrderType.MARKET_TYPE,
                    account_id=self.account_id,
                )
            )
            logger.info(
                f"🔴 Закрыто {self.state} @ {trigger_price:.2f} (сработал трейл)"
            )
        except Exception as e:
            logger.error(f"❌ Ошибка закрытия: {e}")

        # Сброс состояния и мгновенный разворот
        self.state = "IDLE"
        self.lots = 0
        await asyncio.sleep(1)  # Пауза для обновления котировок
        new_dir = "LONG" if close_dir == OrderDirection.SELL else "SHORT"
        await self.open_position(new_dir)
        self.cooldown = False

    async def run_stream(self):
        """Основной цикл: слушаем цены и управляем трейлом"""
        async with self.client.market_data.subscribe_last_prices(
            instruments=[
                SubscribeLastPriceRequest(
                    instrument_id=self.uid,
                    subscription_interval=SubscriptionInterval.FIFTEEN_SECONDS,
                )
            ]
        ) as stream:
            async for msg in stream:
                if not msg.last_prices:
                    continue
                price = quotation_to_float(msg.last_prices[0].price)

                if self.state == "IDLE":
                    await self.open_position("LONG")
                elif self.state in ("LONG", "SHORT"):
                    self.calc_trail(self.state, price)
                    if (self.state == "LONG" and price <= self.trail_p) or (
                        self.state == "SHORT" and price >= self.trail_p
                    ):
                        await self.close_and_reverse(price)


# === ЗАПУСК ===
async def main():
    # Официальный endpoint песочницы Т-Банка (актуален на 2025-2026)
    SANDBOX_TARGET = "sandbox-invest-public-api.tbank.ru:443"

    try:
        # Контекстный менеджер автоматически открывает/закрывает соединение
        async with AsyncClient(TINKOFF_TOKEN, target=SANDBOX_TARGET) as client:
            bot = TradingBot(client)
            await bot.init()
            logger.info("🚀 Бот запущен. Ожидание котировок...")
            await bot.run_stream()
    except KeyboardInterrupt:
        logger.info("🛑 Остановка по запросу пользователя")
    except Exception as e:
        logger.error(f"💥 Критическая ошибка: {e}")


if __name__ == "__main__":
    asyncio.run(main())
