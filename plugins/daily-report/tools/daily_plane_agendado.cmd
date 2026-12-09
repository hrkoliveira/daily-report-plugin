@echo off
rem Disparado pelo Agendador de Tarefas do Windows (seg-sex 11:30).
rem Gera a daily do Squad Dados (Plane + PRs) e envia ao Slack; o log fica em %USERPROFILE%\.claude\daily-plane.log
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"
echo ===== %date% %time% ===== >> "%USERPROFILE%\.claude\daily-plane.log"
python daily_plane.py --enviar --saida "%USERPROFILE%\.claude\daily-plane-ultima.txt" >> "%USERPROFILE%\.claude\daily-plane.log" 2>&1
echo exit %errorlevel% >> "%USERPROFILE%\.claude\daily-plane.log"
