---
name: calculator-controls
apps: calculator
triggers: calculator, calc, add, subtract, plus, minus, multiply, times, divide, divided, percent, square, root, cube, power, squared, double, half, negate, clear, result
priority: 32
---
- When Calculator is open or was just used, always execute follow-up arithmetic on Windows Calculator using desktop_calc rather than replying with mental math.
- Start expression with an operator (+, -, *, /, ^) or bare postfix operation (sqrt, sq, cbrt) to continue directly from the live Display without clearing.
- Use full expressions for new calculations, or ask briefly if the user omitted a number.
