"""Case-local log/temp layout and lossless, opt-in historical migration."""
from __future__ import annotations
import argparse,hashlib,json,shutil
from pathlib import Path

CATEGORIES=('mesh','solver','parallel','postprocess','validation','workflow')
def category(name: str) -> str:
    n=name.lower()
    if any(s in n for s in ('blockmesh','checkmesh','snappy','fluentmesh','surfacemesh')):return 'mesh'
    if any(s in n for s in ('decompose','reconstruct','redistribute','mapfields')):return 'parallel'
    if any(s in n for s in ('solver','foam','initialization')) and 'parse' not in n:return 'solver'
    if any(s in n for s in ('postprocess','particle-diagnostics')):return 'postprocess'
    if any(s in n for s in ('parse','dictionary','validate','validation')):return 'validation'
    return 'workflow'
def log_path(case: Path, name: str) -> Path:
    """One stable path shared by writers and readers; never create loose logs."""
    if Path(name).name!=name:raise ValueError('Expected a log basename')
    (case/'temp').mkdir(parents=True,exist_ok=True)
    path=case/'log'/category(name)/name
    path.parent.mkdir(parents=True,exist_ok=True)
    entry=case/'log/README.md'
    if not entry.exists():
        entry.write_text('# 算例日志入口\n\nmesh/：网格；solver/：求解器；parallel/：分解/重构/映射；postprocess/：后处理；validation/：字典验证；workflow/：环境与启动。\n\n完整托管运行见run-*.log；独立运行如有run-direct.log可直接阅读。集合验证的汇总日志在集合根log/，各程序原始输出保存在本算例上述分类目录。临时数据在算例temp/。\n',encoding='utf-8')
    return path

def sha(path: Path) -> str:return hashlib.sha256(path.read_bytes()).hexdigest()
def organize(case: Path, apply: bool=False, prune_duplicates: bool=False) -> dict:
    case=case.resolve();moves=[]
    # Existing log/run-*.log and workflow logs keep their database-compatible paths.
    for p in sorted(case.iterdir()):
        if p.is_file() and not p.is_symlink() and (p.name.startswith('log.') or p.suffix=='.log'):
            moves.append((p,case/'log'/category(p.name)/p.name,'log'))
    legacy=case/'logs'
    if legacy.is_dir() and not legacy.is_symlink():
        for p in sorted(legacy.rglob('*')):
            if p.is_file() and not p.is_symlink():
                moves.append((p,case/'log'/category(p.name)/p.relative_to(legacy),'log'))
    runtime=case/'task/.runtime'
    if runtime.is_dir():
        for p in sorted([*runtime.glob('*.log'),*runtime.glob('*-codex.jsonl')]):
            if not p.is_symlink():moves.append((p,case/'log/workflow'/p.name,'log'))
    if runtime.is_dir():
        for p in sorted(runtime.iterdir()):
            if not p.is_symlink() and p.is_dir() and (p.name=='tmp' or p.name.startswith('preflight-')):
                moves.append((p,case/'temp/legacy/task/.runtime'/p.name,'temporary'))
    for base in (case,case/'scripts'):
        if not base.is_dir():continue
        for p in sorted(base.iterdir()):
            if p.is_symlink():continue
            if p.name in ('tmp','.tmp','.mpi','__pycache__') or p.name.startswith('tmp-') or p.suffix=='.tmp':
                rel=p.relative_to(case);moves.append((p,case/'temp/legacy'/rel,'temporary'))
    targets=[str(t) for _,t,_ in moves]
    if len(targets)!=len(set(targets)):raise FileExistsError('Conflicting migration destinations; resolve without overwriting')
    records=[]
    for source,target,kind in moves:
        if target.exists():raise FileExistsError(f'Refuse overwrite: {target}')
        files=[source] if source.is_file() else sorted(p for p in source.rglob('*') if p.is_file())
        hashes={str(p.relative_to(source) if source.is_dir() else Path('.')):sha(p) for p in files}
        records.append(dict(old=str(source.relative_to(case)),new=str(target.relative_to(case)),kind=kind,sha256=hashes))
    if apply:
        for (source,target,_),record in zip(moves,records):
            target.parent.mkdir(parents=True,exist_ok=True);shutil.move(str(source),str(target))
            for rel,digest in record['sha256'].items():
                assert sha(target if rel=='.' else target/rel)==digest,'Migration checksum changed'
        if legacy.is_dir():
            for p in sorted(legacy.rglob('*'),reverse=True):
                if p.is_dir() and not any(p.iterdir()):p.rmdir()
            if not any(legacy.iterdir()):legacy.rmdir()
        (case/'temp').mkdir(exist_ok=True)
        (case/'log').mkdir(exist_ok=True)
    removed=[]
    if prune_duplicates:
        if not apply:raise ValueError('Duplicate cleanup requires --apply')
        # Never prune complete runs, native program logs, or failure diagnostics.
        for group in ('validation','workflow'):
            seen={}
            for p in sorted((case/'log'/group).rglob('*')):
                if not p.is_file() or p.is_symlink() or p.suffix=='.json':continue
                data=p.read_bytes()
                if p.name.startswith('run-') or p.name.endswith('-codex.jsonl') or any(marker in data for marker in (b'ExecutionTime',b'Courant Number',b'OpenFOAM:')):continue
                if not data or any(s in data.lower() for s in (b'fatal',b'traceback',b'failed',b'error:',b'reject')):continue
                digest=hashlib.sha256(data).hexdigest()
                if digest in seen and data==seen[digest].read_bytes():
                    removed.append(dict(removed=str(p.relative_to(case)),retained=str(seen[digest].relative_to(case)),sha256=digest,reason='byte-identical auxiliary log; canonical copy retained'))
                    p.unlink()
                else:seen[digest]=p
    result=dict(case=str(case),applied=apply,moves=records,removed_duplicates=removed)
    if apply:
        index=case/'log/layout-migration.json'
        history=json.loads(index.read_text()) if index.exists() else {'schema':'openfoam-case-layout/v1','operations':[]}
        if records or removed:history['operations'].append(result)
        index.write_text(json.dumps(history,ensure_ascii=False,indent=2)+'\n')
        (case/'log/README.md').write_text('''# 算例日志入口

完整运行：run-*.log（托管）或run-direct.log（人工）；已有记录路径保持不变。

|目录|内容|
|---|---|
|mesh/|网格生成、转换和质量检查|
|solver/|求解器原始stdout/stderr|
|parallel/|分解、重构、映射|
|postprocess/|后处理程序输出|
|validation/|字典与辅助验证|
|workflow/|环境、启动、测试套件和编排日志|

历史原路径、迁移SHA及重复辅助日志的保留副本位置见layout-migration.json。先按old找到new，若new在removed中再跳转retained；历次原始manifest不改写。日志内容和失败依据保留。temp/位于算例根目录，专用于临时文件，不是结果场。
''',encoding='utf-8')
    return result

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--case',type=Path,required=True);p.add_argument('--apply',action='store_true');p.add_argument('--prune-duplicates',action='store_true');a=p.parse_args()
    print(json.dumps(organize(a.case,a.apply,a.prune_duplicates),ensure_ascii=False,indent=2))
if __name__=='__main__':main()
