import sched, time

s = sched.scheduler(time.time, time.sleep)

def say(text):
    print(f"[{time.strftime('%H:%M:%S')}] {text}")

start = time.time()
print("Старт. Отсчет времени от t0 = 0\n")

s.enter(2, 1, say, ("Прошло 2 секунды (приоритет 0 - сработает ПЕРВЫМ)",))
s.enter(2, 0, say, ("Прошло 2 секунды (приоритет 1)",))
s.enter(1, 1, say, ("Прошла 1 секунда",))
s.enterabs(start + 3, 1, say, ("Абсолютное время t0+3 c",))
s.enter(0.5, 1, say, ("Прошло 0.5 секунды",))

print("Очередь до run():", len(s.queue), "задач")
print("run() блокирует поток, пока все задачи не выполнятся: \n")
s.run()
print("\nГотово. Пустая очередь?", s.empty())
print("Элементы очереди:")
for i, task in enumerate(s.queue):
    print(f"{i + 1}. Время = {task.time:.3f}, Приоритет = {task.priority}, Действие = '{task.action.__name__}'")