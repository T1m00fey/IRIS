# ER-диаграмма CRM IRIS

Диаграмма отражает таблицы CRM и непосредственно связанные таблицы Backend. `UK` обозначает уникальное ограничение. У `calls` и `tickets` внешние ключи на клиента и счёт независимые и допускают `NULL`. У `tickets.call_id` также допустим `NULL`. [Аудит и индексы](DATABASE_AUDIT.md) · [Общая модель Backend](DATA_MODEL.md)

```mermaid
erDiagram
    customers ||--o{ accounts : owns
    addresses ||--o{ accounts : serves
    tariffs ||--o{ accounts : defines
    accounts ||--o{ payments : receives
    addresses ||--o{ incidents : has
    accounts ||--o| account_voice_pins : protects
    customers ||--o{ crm_customer_notes : has
    auth_users ||--o{ crm_customer_notes : authors
    employees |o--o| auth_users : links
    customers |o--o{ calls : concerns
    accounts |o--o{ calls : concerns
    customers |o--o{ tickets : concerns
    accounts |o--o{ tickets : concerns
    calls |o--o{ tickets : originates
    employees |o--o{ tickets : handles

    customers {
        string id PK
        string full_name
        string phone
        string status
    }
    accounts {
        string number PK
        string customer_id FK
        string address_id FK
        string tariff_id FK
        string apartment "nullable"
        int balance_kopecks
        string service_status
        string equipment "nullable"
    }
    addresses {
        string id PK
        string label
    }
    tariffs {
        string id PK
        string name
        int speed_mbps
        int monthly_fee_kopecks
    }
    payments {
        string id PK
        string account_number FK
        int amount_kopecks
        string status
        datetime paid_at
        datetime credited_at "nullable"
    }
    incidents {
        string id PK
        string address_id FK
        string title
        string description
        string status
        datetime started_at
        datetime estimated_resolution_at "nullable"
    }
    crm_customer_notes {
        int id PK
        string customer_id FK
        string author_id FK
        string author_name "historical snapshot"
        text text
        datetime created_at
    }
    account_voice_pins {
        string account_number PK, FK
        string password_hash
        int failures
        datetime locked_until "nullable"
    }
    auth_users {
        string id PK
        string username UK
        string employee_id FK, UK "nullable"
    }
    employees {
        string id PK
    }
    calls {
        string id PK
        string customer_id FK "nullable"
        string account_number FK "nullable"
        datetime started_at
    }
    tickets {
        string id PK
        string customer_id FK "nullable"
        string account_number FK "nullable"
        string call_id FK "nullable"
        string assigned_employee_id FK "nullable"
        datetime created_at
    }
```

У смежных сущностей показаны ключи и поля, участвующие в чтении CRM. Активность инцидента — фильтр по статусу в запросе. Таблицы локальной SQLite Voice относятся к другому файлу и связаны с Backend через сервисный API. [Модели CRM](../backend/app/core/crm_models.py) · [Операционные модели](../backend/app/core/operations_models.py) · [Авторизация](../backend/app/auth/models.py) · [Интеграция Voice](VOICE_CORE_INTEGRATION.md)
