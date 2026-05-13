#!/usr/bin/env python3
"""
Code Review & Unit Test Generation Agent
Usage:
    python agent.py --diff <git_diff_file>          # 从diff文件分析
    python agent.py --file <python_file>            # 直接分析单个文件
    python agent.py --commit <commit_hash>          # 分析某次commit的变更
"""

import argparse
import subprocess
import sys
import re
import os
import tempfile
from typing import List, Dict, Tuple
import openai
from git import Repo

# 初始化OpenAI客户端（请设置环境变量 OPENAI_API_KEY）
client = openai.OpenAI(api_key=os.environ.get("OPENAI_API_KEY"))

class CodeReviewAgent:
    def __init__(self, model="gpt-4o-mini"):
        self.model = model
        self.max_self_heal_rounds = 3

    def get_diff_from_file(self, diff_path: str) -> str:
        with open(diff_path, "r") as f:
            return f.read()

    def get_diff_from_commit(self, repo_path: str, commit_hash: str) -> str:
        repo = Repo(repo_path)
        commit = repo.commit(commit_hash)
        if not commit.parents:
            diff = repo.git.show(commit_hash, format="")
        else:
            diff = repo.git.diff(commit.parents[0].hexsha, commit_hash)
        return diff

    def parse_diff(self, diff_text: str) -> Dict:
        """提取新增/修改的函数名及所在文件"""
        # 简化版：通过正则匹配 def xxx( 或 async def xxx(
        pattern = r"^\+.*def\s+(\w+)\s*\("
        lines = diff_text.splitlines()
        functions = []
        for line in lines:
            m = re.search(pattern, line)
            if m:
                functions.append(m.group(1))
        return {"functions": functions, "raw_diff": diff_text}

    def generate_initial_tests(self, diff_info: Dict) -> str:
        """调用LLM生成pytest代码"""
        prompt = f"""
你是一个单元测试专家。以下是一个代码变更的diff（可能包含新增或修改的函数）。
请为其中出现的每个函数生成完整的pytest测试用例，要求：
- 使用 pytest 框架
- 包含正常值、边界值、异常值测试
- 自动生成必要的mock（如果函数调用了外部依赖，如数据库、HTTP等，用 unittest.mock 模拟）
- 输出只包含Python代码，不要额外解释

变更的diff内容：
{diff_info['raw_diff']}

需要测试的函数名：{diff_info['functions']}

请输出纯python代码：
"""
        response = client.chat.completions.create(
            model=self.model,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.2
        )
        test_code = response.choices[0].message.content
        # 清理markdown包裹
        test_code = re.sub(r"```python\n?|```", "", test_code)
        return test_code

    def run_pytest(self, test_code: str, target_file: str = None) -> Tuple[bool, str]:
        """将测试代码写入临时文件并执行pytest，返回(是否成功, stdout+stderr)"""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".py", delete=False) as f:
            f.write(test_code)
            test_file = f.name
        try:
            # 如果提供了目标文件，将其加入PYTHONPATH以便导入
            env = os.environ.copy()
            if target_file and os.path.exists(target_file):
                env["PYTHONPATH"] = os.path.dirname(os.path.abspath(target_file)) + ":" + env.get("PYTHONPATH", "")
            result = subprocess.run(
                ["pytest", test_file, "-v", "--tb=short"],
                capture_output=True,
                text=True,
                env=env
            )
            success = result.returncode == 0
            log = result.stdout + result.stderr
            return success, log
        finally:
            os.unlink(test_file)

    def self_heal(self, test_code: str, error_log: str) -> str:
        """根据错误日志让LLM修复测试代码"""
        prompt = f"""
之前的测试代码执行失败，错误信息如下：
{error_log}

请根据错误信息修改测试代码，只输出修改后的完整python代码：
{test_code}
"""
        response = client.chat.completions.create(
            model=self.model,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.2
        )
        fixed_code = response.choices[0].message.content
        fixed_code = re.sub(r"```python\n?|```", "", fixed_code)
        return fixed_code

    def generate_quality_report(self, diff_info: Dict, final_test_code: str, test_passed: bool) -> str:
        """生成代码质量报告"""
        prompt = f"""
基于以下代码变更和最终生成的测试代码，请输出一份简短的代码质量报告（200字以内），包括：
- 圈复杂度预估
- 未捕获的异常路径提醒
- 测试覆盖率建议

变更diff：
{diff_info['raw_diff'][:1000]}

测试代码（最终版）：
{final_test_code[:1000]}

测试是否通过：{test_passed}
"""
        response = client.chat.completions.create(
            model=self.model,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.3
        )
        return response.choices[0].message.content

    def run(self, diff_text: str, target_file: str = None):
        print("[Step 1] 解析diff...")
        diff_info = self.parse_diff(diff_text)
        if not diff_info["functions"]:
            print("未检测到新增或修改的函数，退出。")
            return
        print(f"检测到函数: {diff_info['functions']}")

        print("[Step 2] 生成初始测试代码...")
        test_code = self.generate_initial_tests(diff_info)
        print("初始测试代码生成完毕。")

        print("[Step 3] 执行测试并自愈...")
        success, log = self.run_pytest(test_code, target_file)
        round_num = 1
        while not success and round_num <= self.max_self_heal_rounds:
            print(f"测试失败，开始第{round_num}轮自愈...")
            test_code = self.self_heal(test_code, log)
            success, log = self.run_pytest(test_code, target_file)
            round_num += 1

        if success:
            print("[Step 4] 测试全部通过！")
        else:
            print(f"[Step 4] 经过{self.max_self_heal_rounds}轮修复仍未通过，请人工介入。")

        print("[Step 5] 生成代码质量报告...")
        report = self.generate_quality_report(diff_info, test_code, success)
        print("\n===== 代码质量报告 =====\n", report)

        # 保存最终测试代码
        with open("generated_test.py", "w") as f:
            f.write(test_code)
        print("\n最终测试代码已保存到 generated_test.py")

def main():
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--diff", help="包含git diff内容的文件路径")
    group.add_argument("--file", help="单个Python文件路径（自动生成空diff占位）")
    group.add_argument("--commit", nargs=2, metavar=("REPO_PATH", "COMMIT_HASH"), help="仓库路径和commit hash")
    parser.add_argument("--target", help="被测文件路径（用于导入）")
    args = parser.parse_args()

    agent = CodeReviewAgent()

    if args.diff:
        diff_text = agent.get_diff_from_file(args.diff)
    elif args.file:
        # 针对单个文件，构造一个模拟diff（显示全部内容）
        with open(args.file, "r") as f:
            content = f.read()
        diff_text = f"diff --git a/{args.file} b/{args.file}\n--- a/{args.file}\n+++ b/{args.file}\n+{content.replace(chr(10), chr(10)+'+')}"
    elif args.commit:
        diff_text = agent.get_diff_from_commit(args.commit[0], args.commit[1])

    agent.run(diff_text, target_file=args.target)

if __name__ == "__main__":
    main()