"""
自动提示词优化系统 - 主入口
自动迭代优化 system prompt，直到达到目标通过率或达到最大迭代次数。
"""
import asyncio
import os
import sys
import json
import time
import logging
from datetime import datetime

from utils import load_config, setup_logging, read_test_cases, save_results, save_system_prompt
from generator import generate_responses
from evaluator import evaluate_responses, get_failed_cases, get_evaluation_summary
from optimizer import optimize_prompt

logger = logging.getLogger("prompt_optimizer")


class PromptOptimizer:
    """自动提示词优化器"""

    def __init__(self, config_path: str = "config.yaml"):
        self.config = load_config(config_path)
        self.logger = setup_logging(self.config)
        self.output_dir = self.config["paths"]["output_dir"]
        os.makedirs(self.output_dir, exist_ok=True)

        # 优化历史
        self.history: list[dict] = []
        self.best_prompt: str = ""
        self.best_pass_rate: float = 0.0
        self.best_iteration: int = 0

    def _format_history_log(self) -> str:
        """格式化历史优化记录，供优化器参考"""
        if not self.history:
            return ""

        lines = []
        for h in self.history[-5:]:  # 只保留最近 5 轮
            lines.append(f"### 迭代 {h['iteration']}")
            lines.append(f"- 通过率: {h['pass_rate']:.1%}")
            lines.append(f"- 修改摘要: {h['changes_summary']}")
            lines.append(f"- 策略: {h['strategy']}")
            lines.append(f"- 信心: {h['confidence']}")
            lines.append("")

        return "\n".join(lines)

    async def run(self):
        """执行完整的自动优化流程"""
        opt_cfg = self.config["optimization"]
        max_iterations = opt_cfg["max_iterations"]
        target_rate = opt_cfg["target_pass_rate"]
        initial_prompt = opt_cfg.get("initial_system_prompt", "")

        # 1. 读取测试集
        excel_path = self.config["paths"]["input_excel"]
        logger.info(f"📂 读取测试集: {excel_path}")
        cases = read_test_cases(excel_path)
        logger.info(f"  共 {len(cases)} 个测试用例")

        if not cases:
            logger.error("测试集为空，退出")
            return

        # 2. 确定初始 prompt
        current_prompt = initial_prompt
        if not current_prompt and cases[0].get("system"):
            current_prompt = cases[0]["system"]
            logger.info(f"  使用 Excel 中的 system prompt 作为初始版本")
        elif not current_prompt:
            logger.warning("  未设置初始 system prompt，将使用空字符串")

        logger.info(f"\n{'='*60}")
        logger.info(f"🚀 自动提示词优化系统启动")
        logger.info(f"  目标通过率: {target_rate:.1%}")
        logger.info(f"  最大迭代次数: {max_iterations}")
        logger.info(f"  测试用例数: {len(cases)}")
        logger.info(f"{'='*60}\n")

        # 3. 迭代优化
        for iteration in range(1, max_iterations + 1):
            iter_start = time.time()

            logger.info(f"\n{'─'*60}")
            logger.info(f"📌 迭代 {iteration}/{max_iterations}")
            logger.info(f"{'─'*60}")

            # 3a. 生成模型回复
            logger.info(f"\n[步骤 1/3] 生成模型回复...")
            generated_cases = await generate_responses(cases, current_prompt, self.config)

            # 3b. 评估回复
            logger.info(f"\n[步骤 2/3] 评估模型回复...")
            evaluated_cases, pass_rate = await evaluate_responses(
                generated_cases,
                opt_cfg["criteria"],
                self.config,
            )

            # 输出评估摘要
            summary = get_evaluation_summary(evaluated_cases)
            logger.info(f"\n📊 评估摘要:")
            logger.info(f"  通过: {summary['passed']}/{summary['total']}")
            logger.info(f"  通过率: {summary['pass_rate']:.1%}")
            if summary["failure_reasons"]:
                logger.info(f"  失败原因分布:")
                for reason, count in sorted(summary["failure_reasons"].items(), key=lambda x: -x[1])[:5]:
                    logger.info(f"    - {reason}: {count} 个")

            # 保存本轮结果
            iter_output = os.path.join(self.output_dir, f"iter_{iteration:02d}.xlsx")
            save_results(excel_path, iter_output, evaluated_cases)

            # 更新最佳记录
            if pass_rate > self.best_pass_rate:
                self.best_prompt = current_prompt
                self.best_pass_rate = pass_rate
                self.best_iteration = iteration
                best_output = os.path.join(self.output_dir, "best_system_prompt.txt")
                save_system_prompt(best_output, current_prompt, iteration, pass_rate)
                logger.info(f"\n🏆 新最佳记录! 通过率: {pass_rate:.1%}")

            # 3c. 判断是否达标
            if pass_rate >= target_rate:
                logger.info(f"\n🎉 达标! 通过率 {pass_rate:.1%} >= 目标 {target_rate:.1%}")
                self.history.append({
                    "iteration": iteration,
                    "pass_rate": pass_rate,
                    "changes_summary": "达标，停止优化",
                    "strategy": "-",
                    "confidence": "-",
                    "status": "SUCCESS",
                })
                break

            # 3d. 优化 prompt
            if iteration < max_iterations:
                logger.info(f"\n[步骤 3/3] 优化 system prompt...")

                failed_cases = get_failed_cases(evaluated_cases)
                history_log = self._format_history_log()

                opt_result = await optimize_prompt(
                    current_prompt=current_prompt,
                    failed_cases=failed_cases,
                    all_cases=evaluated_cases,
                    pass_rate=pass_rate,
                    iteration=iteration,
                    config=self.config,
                    history_log=history_log,
                )

                current_prompt = opt_result["optimized_prompt"]

                self.history.append({
                    "iteration": iteration,
                    "pass_rate": pass_rate,
                    "changes_summary": opt_result["changes_summary"],
                    "strategy": opt_result["strategy"],
                    "confidence": opt_result["confidence"],
                    "status": "OPTIMIZED",
                })

                # 保存每轮的 prompt
                prompt_output = os.path.join(self.output_dir, f"prompt_iter_{iteration:02d}.txt")
                save_system_prompt(prompt_output, current_prompt, iteration, pass_rate)
            else:
                logger.info(f"\n⏰ 已达最大迭代次数 {max_iterations}")
                self.history.append({
                    "iteration": iteration,
                    "pass_rate": pass_rate,
                    "changes_summary": "达到最大迭代次数",
                    "strategy": "-",
                    "confidence": "-",
                    "status": "MAX_ITER",
                })

            iter_elapsed = time.time() - iter_start
            logger.info(f"\n⏱️  本轮耗时: {iter_elapsed:.1f}s")

        # 4. 输出最终报告
        self._print_final_report()

    def _print_final_report(self):
        """输出最终优化报告"""
        logger.info(f"\n{'='*60}")
        logger.info(f"📋 最终优化报告")
        logger.info(f"{'='*60}")

        for h in self.history:
            status_emoji = {"SUCCESS": "🎉", "OPTIMIZED": "🔄", "MAX_ITER": "⏰"}.get(h["status"], "❓")
            logger.info(f"  {status_emoji} 迭代 {h['iteration']}: "
                       f"通过率 {h['pass_rate']:.1%} | {h['strategy']}")

        logger.info(f"\n  🏆 最佳结果: 迭代 {self.best_iteration}, 通过率 {self.best_pass_rate:.1%}")
        logger.info(f"  📁 最佳 prompt 已保存至: {os.path.join(self.output_dir, 'best_system_prompt.txt')}")
        logger.info(f"  📁 各轮结果已保存至: {self.output_dir}/")

        # 保存完整历史 JSON
        history_path = os.path.join(self.output_dir, "optimization_history.json")
        with open(history_path, "w", encoding="utf-8") as f:
            json.dump({
                "timestamp": datetime.now().isoformat(),
                "best_iteration": self.best_iteration,
                "best_pass_rate": self.best_pass_rate,
                "history": self.history,
            }, f, ensure_ascii=False, indent=2)

        logger.info(f"  📁 优化历史已保存至: {history_path}")
        logger.info(f"{'='*60}")


async def main():
    import argparse

    parser = argparse.ArgumentParser(description="自动提示词优化系统")
    parser.add_argument("-c", "--config", default="config.yaml", help="配置文件路径 (默认: config.yaml)")
    args = parser.parse_args()

    optimizer = PromptOptimizer(args.config)
    await optimizer.run()


if __name__ == "__main__":
    asyncio.run(main())
