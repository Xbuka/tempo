# Case fail_01_arch_layer_leak

Domain scorer directly opens SQLite DB, sends HTTP POST to vendor SaaS, and mutates Bronze source file inside calculate_score().
