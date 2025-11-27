# backtrader_mcp_official_final.py
# Run: uv run backtrader_mcp_official_final.py stdio
# Install: uv run mcp install backtrader_mcp_official_final.py

import ccxt.async_support as ccxt
import backtrader as bt
import pandas as pd
import plotly.graph_objects as go
import plotly.io as pio
import base64
import asyncio
from datetime import datetime
from typing import Optional

from mcp.server.fastmcp import FastMCP, Context
from mcp.types import CallToolResult, TextContent, ImageContent


mcp = FastMCP(
    name="Backtrader MCP Server",
)


# ==================== Prompt: AI Generates Full Strategy Code ====================
@mcp.prompt(title="Generate Backtrader Strategy Code")
def generate_strategy_code(description: str) -> str:
    """
    Generate a complete, standalone Backtrader Strategy class from natural language.
    """
    return f"""
You are a senior quantitative developer.

Write a **complete, standalone Python script** that defines a Backtrader trading strategy for:

{description}

MANDATORY RULES:
1. Include ALL required imports: import backtrader as bt + indicators (e.g. from backtrader.indicators import SMA, RSI)
2. Define class inheriting from bt.Strategy
3. Use self.params for configurable values
4. Implement __init__() and next() methods with self.buy()/self.sell()/self.close()
5. Code must run directly with exec() — no missing symbols

Example:
import backtrader as bt
from backtrader.indicators import SMA, RSI

class DualSMA(bt.Strategy):
    params = (('fast', 10), ('slow', 30))
    def __init__(self):
        self.fast_sma = SMA(period=self.p.fast)
        self.slow_sma = SMA(period=self.p.slow)
    def next(self):
        if not self.position and self.fast_sma > self.slow_sma:
            self.buy()
        elif self.position and self.fast_sma < self.slow_sma:
            self.close()
"""


# ==================== The One Tool: run_backtest (Full Progress via Official Callback) ====================
@mcp.tool()
async def run_backtest(
    exchange: str = "binance",
    symbol: str = "BTC/USDT",
    timeframe: str = "1h",
    from_date: str = "2023-01-01",
    to_date: Optional[str] = None,
    strategy_code: str = "",
    initial_cash: float = 10000.0,
    commission: float = 0.00075,
    slippage: float = 0.0005,
    leverage: Optional[int] = None,
    ctx: Context = None
) -> CallToolResult:
    """
    Complete backtest: fetch data + simulate + plot, with real-time progress via official cerebro.notify callback.

    Args:
        exchange (str): binance | bybit | okx
        symbol (str): BTC/USDT or BTC/USDT:USDT for perpetual
        timeframe (str): 1m, 5m, 1h, 4h, 1d
        from_date (str): Start date YYYY-MM-DD
        to_date (str): End date YYYY-MM-DD (optional)
        strategy_code (str): Full Python code with imports and Strategy class
        initial_cash (float): Starting capital
        commission (float): Taker fee rate
        slippage (float): Slippage rate
        leverage (int): Futures leverage (optional)
    """
    if not strategy_code.strip():
        return CallToolResult(content=[TextContent(type="text", text="Error: strategy_code required")], isError=True)

    await ctx.info("Official Backtrader progress mode activated")

    # Step 1: Fetch data with progress (unchanged)
    await ctx.report_progress(0, 100, "Fetching data from exchange...")

    try:
        ex = getattr(ccxt, exchange)({"enableRateLimit": True})
        since = ex.parse8601(f"{from_date}T00:00:00Z")
        all_ohlcv = []
        batch = 0

        while True:
            batch_data = await ex.fetch_ohlcv(symbol, timeframe, since, limit=1000)
            if not batch_data:
                break
            all_ohlcv.extend(batch_data)
            since = batch_data[-1][0] + 1
            batch += 1

            if batch % 5 == 0:
                progress = min(batch * 8, 80)  # 80% for data fetch
                await ctx.report_progress(progress, 100, f"Fetched {len(all_ohlcv):,} candles ({progress}%)")

            if len(batch_data) < 1000:
                break

        await ex.close()
        await ctx.report_progress(80, 100, "Data ready. Executing strategy...")

        df = pd.DataFrame(all_ohlcv, columns=["ts", "open", "high", "low", "close", "volume"])
        df["ts"] = pd.to_datetime(df["ts"], unit="ms")
        df.set_index("ts", inplace=True)
        data_feed = bt.feeds.PandasData(dataname=df)

        # Step 2: Load strategy
        local_ns = {}
        exec(strategy_code, {}, local_ns)
        StrategyClass = next(
            v for v in local_ns.values()
            if isinstance(v, type) and issubclass(v, bt.Strategy) and v is not bt.Strategy
        )

        # Step 3: Setup Cerebro
        cerebro = bt.Cerebro(stdstats=False)
        cerebro.addstrategy(StrategyClass)
        cerebro.adddata(data_feed)
        cerebro.broker.setcash(initial_cash)
        cerebro.broker.setcommission(commission=commission)
        cerebro.broker.set_slippage_perc(slippage)
        if leverage:
            cerebro.broker.setcommission(commission=0.0004, leverage=leverage)

        cerebro.addanalyzer(bt.analyzers.SharpeRatio, _name="sharpe")
        cerebro.addanalyzer(bt.analyzers.DrawDown, _name="drawdown")

        total_bars = len(df)
        processed_bars = 0
        last_reported = 0

        # OFFICIAL CALLBACK: Fires on data/broker events (e.g., bar advancement)
        def notify_callback(msg, *args, **kwargs):
            nonlocal processed_bars, last_reported
            if msg == "data" and args and args[0] is data_feed:  # Data feed advanced
                processed_bars += 1
                progress = int((processed_bars / total_bars) * 20) + 80  # 20% for simulation (80-100%)
                if progress > last_reported + 1:  # Report every ~1% to avoid spam
                    asyncio.create_task(  # Non-blocking async report
                        ctx.report_progress(
                            progress, 100,
                            f"Simulating... {processed_bars:,}/{total_bars:,} bars ({progress}%)"
                        )
                    )
                    last_reported = progress

        cerebro.addnotifycallback(notify_callback)

        await ctx.report_progress(80, 100, f"Starting simulation on {total_bars:,} bars...")

        # Step 4: Run with official notifications
        results = cerebro.run()
        strat = results[0]

        final = cerebro.broker.getvalue()
        ret = (final / initial_cash - 1) * 100
        sharpe = strat.analyzers.sharpe.get_analysis().get("sharperatio", 0) or 0.0
        dd = strat.analyzers.drawdown.get_analysis().get("max", {}).get("drawdown", 0)

        # Step 5: Plot
        await ctx.report_progress(99, 100, "Generating chart...")
        equity = strat.broker.get_value_history()
        fig = go.Figure()
        fig.add_trace(go.Scatter(y=equity, mode="lines", name="Equity Curve"))
        fig.update_layout(title=f"{symbol} Backtest", template="plotly_dark", height=600)

        await ctx.report_progress(100, 100, "Done!")

        return CallToolResult(content=[
            TextContent(type="text", text=f"""
Backtest Complete!

Symbol     : {symbol}
Candles    : {total_bars:,}
Final Value: ${final:,.2f}
Return     : {ret:+.2f}%
Sharpe     : {sharpe:.3f}
Max DD     : {dd:.2f}%
            """.strip()),
            ImageContent(
                type="image",
                data=base64.b64encode(pio.to_image(fig, format="png")),
                mimeType="image/png"
            )
        ])

    except Exception as e:
        import traceback
        error = f"Failed: {str(e)}\n{traceback.format_exc()}"
        await ctx.error(error)
        return CallToolResult(content=[TextContent(type="text", text=error)], isError=True)


if __name__ == "__main__":
    mcp.run()