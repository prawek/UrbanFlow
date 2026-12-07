# Первый этап

[Условия упражнений](stage-1-simpy.md), схемы и четыре реализации собраны здесь.
При переходе на реальные данные из четырёх моделей выбрали [stage1_lev](stage1_lev/README.md).
Её общие процессы SimPy перенесены в [движок библиотеки](../urbanflow/engine).
Учебные сценарии по-прежнему проверяют эти процессы.

Для запуска из корня проекта установите зависимости и выберите упражнение.

```powershell
python -m pip install -r stage1_test_model/stage1_lev/requirements.txt
python -X utf8 -m stage1_test_model --exercise 8 --seed 42
python -X utf8 -m unittest discover -s stage1_test_model -q
```

[Независимые упражнения](stage1-dao/README.md) запускаются отдельно.
Две другие реализации находятся в [архиве](archive).
