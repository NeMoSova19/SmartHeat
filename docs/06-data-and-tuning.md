# 06 — Сбор данных и тюнинг

## Цель

Собрать 5–7 дней работы системы, затем офлайн (на компьютере + ИИ) определить:
1. Тепловые характеристики каждой комнаты
2. Оптимальные PID-коэффициенты
3. Кривую погодокомпенсации
4. Пороги детекции окон
5. Профили комнат

---

## 1. Формат логов

### CSV на ESP32 (LittleFS)

Файл: `/logs/data.csv`

```csv
ts,t1,h1,t2,h2,t3,h3,t4,h4,t_out,t_rad,boiler,pid_out,setpoint,duty,flags
1698019200,22.35,45.2,21.80,42.0,20.10,55.1,19.50,48.0,5.2,45.3,1,0.65,22.0,0.60,0x00
1698019230,22.37,45.1,21.82,42.1,20.12,55.0,19.51,48.0,5.2,48.1,1,0.63,22.0,0.60,0x00
```

| Поле | Тип | Описание |
|------|-----|----------|
| ts | uint32 | Unix timestamp UTC |
| t1..t4 | float | Температура комнат 1–4 (°C) |
| h1..h4 | float | Влажность комнат 1–4 (%) |
| t_out | float | Температура улицы (°C) |
| t_rad | float | Температура батареи (°C) |
| boiler | 0/1 | Текущее состояние реле |
| pid_out | float | Выход PID (0.0–1.0) |
| setpoint | float | Текущая уставка (°C) |
| duty | float | Текущая скважность ШИМ (0.0–1.0) |
| flags | hex | Битовые флаги (окно открыто, stale, alarm) |

### Флаги (flags)

| Бит | Значение |
|-----|----------|
| 0 | Окно открыто в комнате 1 |
| 1 | Окно открыто в комнате 2 |
| 2 | Окно открыто в комнате 3 |
| 3 | Окно открыто в комнате 4 |
| 4 | Спутник 1 stale |
| 5 | Спутник 2 stale |
| 6 | Спутник 3 stale |
| 7 | Спутник 4 stale |

### Интервал записи

| Место | Интервал | Объём за 7 дней |
|-------|----------|-----------------|
| LittleFS (ESP32) | 30 сек | ~2.5 MB |
| Сервер (из батчей) | 10 сек | ~7 MB |

На ESP32 с 8 MB flash (LittleFS ~2–4 MB доступно) вмещается ~7 дней.
На сервере — без ограничений.

---

## 2. Скачивание данных

### Через веб-интерфейс ESP32

```
GET http://smartheat.local/api/logs/download?from=2024-01-01&to=2024-01-07
→ Content-Disposition: attachment; filename="smartheat_2024-01-01_2024-01-07.csv"
```

### Через сервер

Если логи отправлялись на сервер — скачать оттуда (удобнее, более частый шаг).

---

## 3. Анализ данных (Python + ИИ)

### Необходимые инструменты

```
pip install numpy scipy pandas matplotlib
```

### Шаг 1: Загрузка и визуализация

```python
import pandas as pd
import matplotlib.pyplot as plt

df = pd.read_csv("smartheat_week1.csv")
df['datetime'] = pd.to_datetime(df['ts'], unit='s')

fig, axes = plt.subplots(4, 1, figsize=(16, 12), sharex=True)
axes[0].plot(df['datetime'], df['t1'], label='Кухня')
axes[0].plot(df['datetime'], df['t2'], label='Зал')
axes[0].plot(df['datetime'], df['t3'], label='Спальня 1')
axes[0].set_ylabel('T комнат (°C)')
axes[0].legend()

axes[1].plot(df['datetime'], df['t_out'], color='blue')
axes[1].set_ylabel('T улица (°C)')

axes[2].plot(df['datetime'], df['t_rad'], color='red')
axes[2].set_ylabel('T батарея (°C)')

axes[3].fill_between(df['datetime'], df['boiler'], alpha=0.3, color='orange')
axes[3].plot(df['datetime'], df['pid_out'], color='green')
axes[3].set_ylabel('Котёл / PID')

plt.tight_layout()
plt.savefig("overview.png", dpi=150)
```

### Шаг 2: Идентификация тепловой модели

```python
from scipy.optimize import curve_fit
import numpy as np

def heating_curve(t, K, tau, T_eq, T0):
    """Экспоненциальная модель нагрева/остывания"""
    return T_eq + (T0 - T_eq) * np.exp(-t / tau)

# Выделить участок нагрева (котёл ВКЛ, окна закрыты)
heating_segment = df[(df['boiler'] == 1) & (df['flags'] & 0x01 == 0)]

# Фит для комнаты 1
time_rel = (heating_segment['ts'] - heating_segment['ts'].iloc[0]).values
temp = heating_segment['t1'].values

params, _ = curve_fit(heating_curve, time_rel, temp, 
                       p0=[0.5, 2000, 25, temp[0]], maxfev=10000)
K, tau, T_eq, T0 = params
print(f"Комната 1: τ = {tau/60:.0f} мин, T_eq = {T_eq:.1f}°C")
```

### Шаг 3: Расчёт характеристик комнат

```python
def analyze_room(df, temp_col, room_name):
    """Полный анализ одной комнаты"""
    results = {}
    
    # 1. Скорость нагрева (°C/мин при котле ВКЛ)
    heating = df[df['boiler'] == 1]
    if len(heating) > 10:
        dt = np.diff(heating[temp_col].values)
        dt_time = np.diff(heating['ts'].values) / 60  # в минутах
        rate = dt / dt_time
        results['heating_rate'] = np.median(rate[rate > 0])
    
    # 2. Скорость остывания (°C/мин при котле ВЫКЛ)
    cooling = df[df['boiler'] == 0]
    if len(cooling) > 10:
        dt = np.diff(cooling[temp_col].values)
        dt_time = np.diff(cooling['ts'].values) / 60
        rate = dt / dt_time
        results['cooling_rate'] = np.median(rate[rate < 0])
    
    # 3. Транспортная задержка (кросс-корреляция boiler vs temp)
    from scipy.signal import correlate
    boiler = df['boiler'].values.astype(float)
    temp = df[temp_col].values
    temp_detrended = temp - np.mean(temp)
    corr = correlate(temp_detrended, boiler - np.mean(boiler), mode='full')
    lags = np.arange(-len(temp)+1, len(temp))
    lag_seconds = lags * 30  # интервал 30 сек
    delay_idx = np.argmax(corr)
    results['transport_delay_min'] = lag_seconds[delay_idx] / 60
    
    # 4. Коэффициент теплопотерь
    # Стационарные участки: котёл ВЫКЛ, dT/dt ≈ 0
    results['heat_loss_per_delta'] = abs(results.get('cooling_rate', 0.02))
    
    return results

for i, name in enumerate(['Кухня', 'Зал', 'Спальня 1', 'Спальня 2'], 1):
    r = analyze_room(df, f't{i}', name)
    print(f"\n{name}:")
    for k, v in r.items():
        print(f"  {k}: {v:.4f}")
```

### Шаг 4: Оптимальные PID-коэффициенты

```python
def pid_from_model(tau, delay, K_process):
    """Расчёт PID по методу IMC (Internal Model Control)"""
    # lambda_c — желаемая постоянная времени замкнутой системы
    # Для отопления: lambda_c = tau (не быстрее системы)
    lambda_c = max(tau, delay * 3)
    
    Kp = tau / (K_process * (lambda_c + delay))
    Ki = Kp / tau
    Kd = Kp * delay / 2
    
    return Kp, Ki, Kd

# Из данных шага 2:
Kp, Ki, Kd = pid_from_model(tau=2700, delay=480, K_process=0.5)
print(f"Рекомендуемые PID: Kp={Kp:.2f}, Ki={Ki:.5f}, Kd={Kd:.2f}")
```

### Шаг 5: Кривая погодокомпенсации

```python
from sklearn.linear_model import LinearRegression

# Стационарные участки: температура комнаты ≈ setpoint (±0.5°C)
stable = df[abs(df['t1'] - df['setpoint']) < 0.5]  # или средневзвешенная

X = (stable['setpoint'] - stable['t_out']).values.reshape(-1, 1)  # ΔT
y = stable['duty'].values

model = LinearRegression().fit(X, y)
A = model.coef_[0]
B = model.intercept_
print(f"Кривая: duty = {A:.4f} × ΔT + {B:.4f}")
```

### Шаг 6: Пороги детекции окон

```python
# Определить нормальную скорость остывания для каждой комнаты
for i in range(1, 5):
    col = f't{i}'
    cooling = df[(df['boiler'] == 0) & (df['flags'] & (1 << (i-1)) == 0)]
    dT = np.diff(cooling[col].values) / (np.diff(cooling['ts'].values) / 60)
    normal_rate = np.percentile(dT[dT < 0], 25)  # 25-й перцентиль остывания
    threshold = normal_rate * 3
    print(f"Комната {i}: normal_cooling={normal_rate:.4f} °C/мин, "
          f"window_threshold={threshold:.4f} °C/мин")
```

---

## 4. Результат анализа: профиль комнаты

После анализа для каждой комнаты создаётся профиль:

```json
{
  "room_id": 1,
  "name": "Кухня",
  "volume_m3": 30,
  "thermal_time_constant_min": 45,
  "heating_rate_degC_per_min": 0.040,
  "cooling_rate_degC_per_min": -0.020,
  "transport_delay_min": 8,
  "coupling_coefficient": 0.035,
  "window_detection_threshold": -0.060,
  "normal_humidity_range": [40, 55],
  "radiator_valve": "open",
  "notes": "Котёл в этой комнате, быстрый отклик"
}
```

Эти профили можно загрузить в ESP32 через веб-интерфейс (NVS или JSON на LittleFS).

---

## 5. Цикл тюнинга

| Итерация | Длительность | Что делаем | Результат |
|----------|-------------|------------|----------|
| 0 | — | Начальные PID (консервативные) | Система работает, медленно реагирует |
| 1 | 5–7 дней | Сбор данных | CSV с первичными данными |
| 1→ | 1 день | Анализ (Python + ИИ) | Профили комнат, новые PID, кривая |
| 2 | 3–5 дней | Работа с новыми параметрами | Валидация улучшений |
| 2→ | 1 день | Повторный анализ | Финальная коррекция |
| 3 | Постоянно | Финальные параметры | Стабильная система |

> Желательно чтобы в период сбора данных была **разная погода**.
> Идеально: межсезонье (осень/весна), когда T_улицы прыгает от +5 до −5.
> Это даст больше информации для модели.

---

## 6. Что отдать ИИ (Claude / GPT)

Промпт для анализа данных:

```
Вот CSV-файл с данными системы отопления за 7 дней.
Столбцы: [описание столбцов].

Задачи:
1. Определи тепловую постоянную времени (τ) для каждой комнаты.
2. Рассчитай скорость нагрева и остывания каждой комнаты.
3. Определи транспортную задержку между включением котла и началом
   роста температуры в каждой комнате.
4. Построй кривую погодокомпенсации: зависимость необходимого duty cycle
   от разницы (setpoint - T_outside).
5. Определи пороги детекции открытого окна для каждой комнаты.
6. Рассчитай оптимальные PID-коэффициенты (Kp, Ki, Kd) методом IMC.
7. Составь профиль каждой комнаты в формате JSON.
8. Есть ли аномалии или проблемы в данных?

Текущие параметры: Kp=10, Ki=0.005, Kd=1.0, T_cycle=600s.
```
