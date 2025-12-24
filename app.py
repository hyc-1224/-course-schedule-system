from flask import Flask, render_template, request, jsonify, session, redirect, url_for
from flask_socketio import SocketIO, emit, join_room, leave_room
import json
import secrets
import copy
import os
from flask_sqlalchemy import SQLAlchemy
from flask_migrate import Migrate
from datetime import datetime
import eventlet

eventlet.monkey_patch()

# 初始化应用
app = Flask(__name__)

# 从环境变量读取配置
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'course-scheduling-secret-key-2024')
app.config['SQLALCHEMY_DATABASE_URI'] = os.environ.get('DATABASE_URL', 'sqlite:///app.db').replace('postgres://',
                                                                                                   'postgresql://')
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

# 初始化数据库
db = SQLAlchemy(app)
migrate = Migrate(app, db)

# 初始化Socket.IO，使用Redis作为消息队列（Railway会自动提供REDIS_URL）
if os.environ.get('REDIS_URL'):
    socketio = SocketIO(app,
                        async_mode='eventlet',
                        cors_allowed_origins="*",
                        message_queue=os.environ.get('REDIS_URL'),
                        logger=True,
                        engineio_logger=True)
else:
    socketio = SocketIO(app,
                        async_mode='eventlet',
                        cors_allowed_origins="*",
                        logger=True,
                        engineio_logger=True)


# ================== 数据库模型 ==================

class User(db.Model):
    __tablename__ = 'users'

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(50), unique=True, nullable=False)
    password = db.Column(db.String(100), nullable=False)
    role = db.Column(db.String(20), nullable=False)  # admin, teacher, student
    name = db.Column(db.String(100), nullable=False)
    color = db.Column(db.String(20), default='#000000')
    schedule_settings = db.Column(db.JSON, default={})
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # 关系
    teacher_relationships = db.relationship('TeacherStudent', foreign_keys='TeacherStudent.teacher_id',
                                            back_populates='teacher')
    student_relationships = db.relationship('TeacherStudent', foreign_keys='TeacherStudent.student_id',
                                            back_populates='student')

    def to_dict(self):
        return {
            'username': self.username,
            'role': self.role,
            'name': self.name,
            'color': self.color,
            'schedule_settings': self.schedule_settings or {}
        }


class TeacherStudent(db.Model):
    __tablename__ = 'teacher_students'

    id = db.Column(db.Integer, primary_key=True)
    teacher_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    student_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    # 关系
    teacher = db.relationship('User', foreign_keys=[teacher_id], back_populates='teacher_relationships')
    student = db.relationship('User', foreign_keys=[student_id], back_populates='student_relationships')


class ScheduleCell(db.Model):
    __tablename__ = 'schedule_cells'

    id = db.Column(db.Integer, primary_key=True)
    teacher_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    day = db.Column(db.String(20), nullable=False)  # 周一、周二等
    time_slot = db.Column(db.String(50), nullable=False)  # 09:00-09:30
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'))
    color = db.Column(db.String(20))
    unavailable = db.Column(db.Boolean, default=False)
    unavailable_label = db.Column(db.String(100))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # 关系
    teacher = db.relationship('User', foreign_keys=[teacher_id])
    user = db.relationship('User', foreign_keys=[user_id])


class ConnectedUser(db.Model):
    __tablename__ = 'connected_users'

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(50), nullable=False)
    sid = db.Column(db.String(100), nullable=False)
    connected_at = db.Column(db.DateTime, default=datetime.utcnow)


# ================== 辅助函数 ==================

def get_or_create_default_settings(teacher_id):
    """获取或创建默认设置"""
    DEFAULT_SETTINGS = {
        'start_time': '09:00',
        'end_time': '23:00',
        'interval': 30,  # 分钟
        'unavailable_times': [
            {'start': '12:00', 'end': '14:00', 'label': '午餐时间'},
            {'start': '18:00', 'end': '20:00', 'label': '晚餐时间'}
        ]
    }

    user = User.query.filter_by(username=teacher_id).first()
    if user and user.schedule_settings:
        return user.schedule_settings
    return DEFAULT_SETTINGS


def generate_time_slots(settings):
    """根据设置生成时间槽"""
    if isinstance(settings, str):
        settings = json.loads(settings)

    start_hour, start_minute = map(int, settings['start_time'].split(':'))
    end_hour, end_minute = map(int, settings['end_time'].split(':'))
    interval = settings['interval']

    time_slots = []
    current_hour = start_hour
    current_minute = start_minute

    while current_hour < end_hour or (current_hour == end_hour and current_minute < end_minute):
        start_time = f"{current_hour:02d}:{current_minute:02d}"

        # 计算结束时间
        total_minutes = current_hour * 60 + current_minute + interval
        end_hour_calc = total_minutes // 60
        end_minute_calc = total_minutes % 60
        end_time = f"{end_hour_calc:02d}:{end_minute_calc:02d}"

        # 检查是否超出结束时间
        if end_hour_calc > end_hour or (end_hour_calc == end_hour and end_minute_calc > end_minute):
            break

        time_slots.append(f"{start_time}-{end_time}")

        # 更新下一个时间点
        current_minute += interval
        if current_minute >= 60:
            current_hour += 1
            current_minute -= 60

    return time_slots


def is_time_in_unavailable(start_time, unavailable_times):
    """检查时间是否在不可选时间段内"""
    start_hour, start_minute = map(int, start_time.split(':'))
    start_minutes = start_hour * 60 + start_minute

    for unavailable in unavailable_times:
        unavail_start_hour, unavail_start_minute = map(int, unavailable['start'].split(':'))
        unavail_end_hour, unavail_end_minute = map(int, unavailable['end'].split(':'))

        unavail_start_minutes = unavail_start_hour * 60 + unavail_start_minute
        unavail_end_minutes = unavail_end_hour * 60 + unavail_end_minute

        if unavail_start_minutes <= start_minutes < unavail_end_minutes:
            return True, unavailable['label']

    return False, ""


def init_schedule(teacher_id):
    """初始化教师课表"""
    settings = get_or_create_default_settings(teacher_id)
    time_slots = generate_time_slots(settings)

    week_days = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]

    # 清空现有单元格
    ScheduleCell.query.filter_by(teacher_id=User.query.filter_by(username=teacher_id).first().id).delete()

    # 创建新单元格
    for day in week_days:
        for time_slot in time_slots:
            start_time = time_slot.split('-')[0]
            is_unavailable, label = is_time_in_unavailable(start_time, settings.get('unavailable_times', []))

            teacher = User.query.filter_by(username=teacher_id).first()
            if not teacher:
                continue

            cell = ScheduleCell(
                teacher_id=teacher.id,
                day=day,
                time_slot=time_slot,
                unavailable=is_unavailable,
                unavailable_label=label if is_unavailable else ""
            )
            db.session.add(cell)

    db.session.commit()
    return get_schedule_data(teacher_id)


def get_schedule_data(teacher_id):
    """获取课表数据"""
    teacher = User.query.filter_by(username=teacher_id).first()
    if not teacher:
        return None

    settings = get_or_create_default_settings(teacher_id)
    time_slots = generate_time_slots(settings)
    week_days = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]

    schedule = {}
    for day in week_days:
        schedule[day] = {}
        for time_slot in time_slots:
            cell = ScheduleCell.query.filter_by(
                teacher_id=teacher.id,
                day=day,
                time_slot=time_slot
            ).first()

            if cell:
                schedule[day][time_slot] = {
                    "user": cell.user.username if cell.user else "",
                    "color": cell.color if cell.color else "",
                    "name": cell.user.name if cell.user else "",
                    "unavailable": cell.unavailable,
                    "unavailable_label": cell.unavailable_label or ""
                }
            else:
                schedule[day][time_slot] = {
                    "user": "",
                    "color": "",
                    "name": "",
                    "unavailable": False,
                    "unavailable_label": ""
                }

    return schedule, time_slots, week_days


def create_default_users():
    """创建默认用户（首次部署时使用）"""
    default_users = [
        {'username': 'admin', 'password': 'admin123', 'role': 'admin', 'color': '#FF0000', 'name': '管理员'},
        {'username': 'teacher1', 'password': 'teacher123', 'role': 'teacher', 'color': '#0000FF', 'name': '李老师'},
        {'username': 'teacher2', 'password': 'teacher123', 'role': 'teacher', 'color': '#00FF00', 'name': '王老师'},
        {'username': 'teacher3', 'password': 'teacher123', 'role': 'teacher', 'color': '#FF00FF', 'name': '张老师'},
        {'username': 'student1', 'password': 'student123', 'role': 'student', 'color': '#FFA500', 'name': '张三'},
        {'username': 'student2', 'password': 'student123', 'role': 'student', 'color': '#FF6B6B', 'name': '李四'},
        {'username': 'student3', 'password': 'student123', 'role': 'student', 'color': '#00CED1', 'name': '王五'},
        {'username': 'student4', 'password': 'student123', 'role': 'student', 'color': '#32CD32', 'name': '赵六'},
        {'username': 'student5', 'password': 'student123', 'role': 'student', 'color': '#9370DB', 'name': '孙七'},
    ]

    for user_data in default_users:
        if not User.query.filter_by(username=user_data['username']).first():
            user = User(
                username=user_data['username'],
                password=user_data['password'],
                role=user_data['role'],
                name=user_data['name'],
                color=user_data['color']
            )
            db.session.add(user)

    # 建立师生关系
    relationships = [
        ('teacher1', 'student1'),
        ('teacher1', 'student2'),
        ('teacher2', 'student2'),
        ('teacher2', 'student3'),
    ]

    for teacher_username, student_username in relationships:
        teacher = User.query.filter_by(username=teacher_username).first()
        student = User.query.filter_by(username=student_username).first()

        if teacher and student:
            existing = TeacherStudent.query.filter_by(
                teacher_id=teacher.id,
                student_id=student.id
            ).first()

            if not existing:
                relationship = TeacherStudent(
                    teacher_id=teacher.id,
                    student_id=student.id
                )
                db.session.add(relationship)

    db.session.commit()


# ================== 路由 ==================

@app.route('/')
def index():
    if 'username' not in session:
        return redirect(url_for('login_page'))

    username = session['username']
    role = session['role']

    user = User.query.filter_by(username=username).first()
    if not user:
        session.clear()
        return redirect(url_for('login_page'))

    # 如果是学生，检查是否绑定了教师
    if role == 'student':
        teachers = [rel.teacher.username for rel in user.student_relationships]
        if teachers:
            # 默认显示第一个教师的课表
            teacher_id = teachers[0]
            session['current_teacher'] = teacher_id
        else:
            return render_template('student_no_teacher.html',
                                   username=username,
                                   name=user.name)

    return render_template('index.html',
                           username=username,
                           role=role,
                           name=user.name,
                           color=user.color)


@app.route('/login', methods=['GET', 'POST'])
def login_page():
    """登录页面"""
    if request.method == 'GET':
        return render_template('login.html')
    else:
        username = request.form['username']
        password = request.form['password']

        user = User.query.filter_by(username=username).first()

        if user and user.password == password:
            session['username'] = username
            session['role'] = user.role
            session['color'] = user.color
            return jsonify({'success': True, 'redirect': url_for('index')})

        return jsonify({'success': False, 'message': '用户名或密码错误'})


@app.route('/logout')
def logout():
    """退出登录"""
    session.clear()
    return redirect(url_for('login_page'))


@app.route('/change_password', methods=['POST'])
def change_password():
    """修改密码"""
    if 'username' not in session:
        return jsonify({'success': False, 'message': '未登录'})

    username = session['username']
    data = request.json
    old_password = data.get('old_password')
    new_password = data.get('new_password')

    if not old_password or not new_password:
        return jsonify({'success': False, 'message': '请输入原密码和新密码'})

    user = User.query.filter_by(username=username).first()
    if not user:
        return jsonify({'success': False, 'message': '用户不存在'})

    if user.password != old_password:
        return jsonify({'success': False, 'message': '原密码错误'})

        # 更新密码
    user.password = new_password
    db.session.commit()
    return jsonify({'success': True, 'message': '密码修改成功'})


@app.route('/get_schedule')
def get_schedule():
    """获取当前用户可见的课表"""
    if 'username' not in session:
        return jsonify({'error': '未登录'})

    username = session['username']
    role = session['role']
    teacher_id = None

    if role == 'teacher':
        # 教师只能看到自己的课表
        teacher_id = username

    elif role == 'student':
        # 学生可以看到绑定的教师的课表
        if 'current_teacher' in session:
            teacher_id = session['current_teacher']
        else:
            # 如果没有当前教师，返回学生拥有的第一个教师的课表
            user = User.query.filter_by(username=username).first()
            if user:
                teachers = [rel.teacher.username for rel in user.student_relationships]
                if teachers:
                    teacher_id = teachers[0]
                    session['current_teacher'] = teacher_id
                else:
                    return jsonify({'error': '未分配教师'})
            else:
                return jsonify({'error': '用户不存在'})

    elif role == 'admin':
        # 管理员可以看到所有教师的课表
        teacher_id = request.args.get('teacher_id')
        if not teacher_id:
            # 如果没有指定教师，返回第一个教师的课表
            teachers = User.query.filter_by(role='teacher').all()
            if teachers:
                teacher_id = teachers[0].username
            else:
                return jsonify({'error': '没有教师用户'})

    if not teacher_id:
        return jsonify({'error': '教师不存在'})

    # 检查教师是否存在
    teacher = User.query.filter_by(username=teacher_id).first()
    if not teacher:
        return jsonify({'error': '教师不存在'})

    # 获取课表数据
    schedule_data = get_schedule_data(teacher_id)
    if not schedule_data:
        # 初始化课表
        schedule_data = init_schedule(teacher_id)

    schedule, time_slots, week_days = schedule_data

    return jsonify({
        'schedule': schedule,
        'time_slots': time_slots,
        'week_days': week_days,
        'teacher_id': teacher_id,
        'teacher_name': teacher.name,
        'username': username,
        'role': role,
        'color': session.get('color', '#000000')
    })


@app.route('/refresh_schedule', methods=['POST'])
def refresh_schedule():
    """教师清空自己的课表"""
    if 'username' not in session or session['role'] != 'teacher':
        return jsonify({'success': False, 'message': '权限不足'})

    teacher_id = session['username']

    # 清空课表
    teacher = User.query.filter_by(username=teacher_id).first()
    if teacher:
        cells = ScheduleCell.query.filter_by(teacher_id=teacher.id).all()
        for cell in cells:
            cell.user_id = None
            cell.color = None
        db.session.commit()

    return jsonify({'success': True})


@app.route('/admin_select_cell', methods=['POST'])
def admin_select_cell():
    """管理员选择或清除单元格"""
    if 'username' not in session or session['role'] != 'admin':
        return jsonify({'success': False, 'message': '权限不足'})

    data = request.json
    teacher_id = data.get('teacher_id')
    day = data.get('day')
    time_slot = data.get('time_slot')

    teacher = User.query.filter_by(username=teacher_id).first()
    if not teacher:
        return jsonify({'success': False, 'message': '教师不存在'})

    cell = ScheduleCell.query.filter_by(
        teacher_id=teacher.id,
        day=day,
        time_slot=time_slot
    ).first()

    if not cell:
        return jsonify({'success': False, 'message': '时间不存在'})

    # 管理员可以清除任何人的选择
    cell.user_id = None
    cell.color = None
    db.session.commit()

    # 广播更新
    socketio.emit('cell_updated', {
        'teacher_id': teacher_id,
        'day': day,
        'time_slot': time_slot,
        'user': "",
        'color': "",
        'action': 'unselected',
        'username': session['username']
    }, room=f'teacher_{teacher_id}')

    return jsonify({'success': True})


@app.route('/add_user', methods=['POST'])
def add_user():
    """管理员添加用户"""
    if 'username' not in session:
        return jsonify({'success': False, 'message': '未登录'})

    user = User.query.filter_by(username=session['username']).first()
    if not user or user.role != 'admin':
        return jsonify({'success': False, 'message': '权限不足'})

    username = request.json.get('username')
    password = request.json.get('password')
    name = request.json.get('name')
    role = request.json.get('role')
    teachers = request.json.get('teachers', [])

    if not username or not password:
        return jsonify({'success': False, 'message': '用户名和密码不能为空'})

    if User.query.filter_by(username=username).first():
        return jsonify({'success': False, 'message': '用户已存在'})

    # 生成颜色
    color = f'#{secrets.token_hex(3)[:6]}'

    new_user = User(
        username=username,
        password=password,
        name=name if name else username,
        role=role,
        color=color
    )

    if role == 'teacher':
        new_user.schedule_settings = get_or_create_default_settings(username)

    db.session.add(new_user)
    db.session.flush()  # 获取用户ID

    # 如果是学生，建立师生关系
    if role == 'student' and teachers:
        for teacher_username in teachers:
            teacher = User.query.filter_by(username=teacher_username).first()
            if teacher:
                relationship = TeacherStudent(
                    teacher_id=teacher.id,
                    student_id=new_user.id
                )
                db.session.add(relationship)

    db.session.commit()

    # 如果是教师，初始化课表
    if role == 'teacher':
        init_schedule(username)

    return jsonify({'success': True, 'color': color})


@app.route('/delete_user', methods=['POST'])
def delete_user():
    """管理员删除用户"""
    if 'username' not in session:
        return jsonify({'success': False, 'message': '未登录'})

    user = User.query.filter_by(username=session['username']).first()
    if not user or user.role != 'admin':
        return jsonify({'success': False, 'message': '权限不足'})

    username = request.json.get('username')

    if not username:
        return jsonify({'success': False, 'message': '请指定要删除的用户名'})

    if username == session['username']:
        return jsonify({'success': False, 'message': '不能删除当前登录的用户'})

    if username == 'admin':
        return jsonify({'success': False, 'message': '不能删除管理员账号'})

    user_to_delete = User.query.filter_by(username=username).first()
    if not user_to_delete:
        return jsonify({'success': False, 'message': '用户不存在'})

    # 删除用户
    db.session.delete(user_to_delete)
    db.session.commit()

    return jsonify({'success': True, 'message': '用户删除成功'})


@app.route('/get_all_users')
def get_all_users():
    """获取所有用户列表（按教师分组）"""
    if 'username' not in session:
        return jsonify({'success': False, 'message': '未登录'})

    username = session['username']
    role = session['role']

    # 管理员和教师可以查看用户列表
    if role not in ['admin', 'teacher']:
        return jsonify({'success': False, 'message': '权限不足'})

    user_list = []
    users = User.query.all()

    for user in users:
        # 教师只能看到自己班级的学生和所有教师
        if role == 'teacher' and user.role == 'student':
            # 检查是否是当前教师的学生
            is_student_of_teacher = TeacherStudent.query.filter_by(
                teacher_id=User.query.filter_by(username=username).first().id,
                student_id=user.id
            ).first()

            if not is_student_of_teacher:
                continue

        user_info = {
            'username': user.username,
            'name': user.name,
            'role': user.role,
            'color': user.color
        }

        if user.role == 'student':
            teachers = [rel.teacher.username for rel in user.student_relationships]
            user_info['teachers'] = teachers

        user_list.append(user_info)

    return jsonify({'success': True, 'users': user_list})


@app.route('/get_grouped_users')
def get_grouped_users():
    """获取分组用户列表（管理员专用）"""
    if 'username' not in session:
        return jsonify({'success': False, 'message': '未登录'})

    user = User.query.filter_by(username=session['username']).first()
    if not user or user.role != 'admin':
        return jsonify({'success': False, 'message': '权限不足'})

    # 获取所有教师
    teachers = User.query.filter_by(role='teacher').all()
    teacher_list = []

    for teacher in teachers:
        teacher_data = {
            'id': teacher.username,
            'name': teacher.name,
            'color': teacher.color,
            'students': []
        }

        # 获取该教师的学生
        relationships = TeacherStudent.query.filter_by(teacher_id=teacher.id).all()
        for rel in relationships:
            student = rel.student
            student_data = {
                'username': student.username,
                'name': student.name,
                'color': student.color,
                'teachers': [t.teacher.username for t in student.student_relationships]
            }
            teacher_data['students'].append(student_data)

        teacher_list.append(teacher_data)

    # 获取未分配教师的学生
    all_students = User.query.filter_by(role='student').all()
    unassigned_students = []

    for student in all_students:
        if not student.student_relationships:  # 没有师生关系
            student_data = {
                'username': student.username,
                'name': student.name,
                'color': student.color,
                'teachers': []
            }
            unassigned_students.append(student_data)

    # 按姓名排序
    teacher_list.sort(key=lambda x: x['name'])
    unassigned_students.sort(key=lambda x: x['name'])

    return jsonify({
        'success': True,
        'teachers': teacher_list,
        'unassigned_students': unassigned_students
    })


@app.route('/get_all_teachers')
def get_all_teachers():
    """获取所有教师列表"""
    if 'username' not in session:
        return jsonify({'success': False, 'message': '未登录'})

    teachers = User.query.filter_by(role='teacher').all()
    teacher_list = []

    for teacher in teachers:
        teacher_list.append({
            'id': teacher.username,
            'name': teacher.name,
            'color': teacher.color
        })

    return jsonify({'success': True, 'teachers': teacher_list})


@app.route('/get_students_by_teacher/<teacher_id>')
def get_students_by_teacher(teacher_id):
    """获取教师的学生列表"""
    if 'username' not in session:
        return jsonify({'success': False, 'message': '未登录'})

    teacher = User.query.filter_by(username=teacher_id).first()
    if not teacher or teacher.role != 'teacher':
        return jsonify({'success': False, 'message': '教师不存在'})

    students = []
    relationships = TeacherStudent.query.filter_by(teacher_id=teacher.id).all()

    for rel in relationships:
        student = rel.student
        students.append({
            'username': student.username,
            'name': student.name,
            'color': student.color
        })

    return jsonify({'success': True, 'students': students})


@app.route('/get_teachers_for_student')
def get_teachers_for_student():
    """获取学生可选的教师列表"""
    if 'username' not in session or session['role'] != 'student':
        return jsonify({'success': False, 'message': '权限不足'})

    username = session['username']
    student = User.query.filter_by(username=username).first()

    if not student:
        return jsonify({'success': False, 'message': '用户不存在'})

    teacher_list = []
    relationships = TeacherStudent.query.filter_by(student_id=student.id).all()

    for rel in relationships:
        teacher = rel.teacher
        teacher_list.append({
            'id': teacher.username,
            'name': teacher.name,
            'color': teacher.color
        })

    return jsonify({'success': True, 'teachers': teacher_list})


@app.route('/get_unassigned_students')
def get_unassigned_students():
    """获取未分配给当前教师的学生"""
    if 'username' not in session:
        return jsonify({'success': False, 'message': '未登录'})

    teacher = User.query.filter_by(username=session['username']).first()
    if not teacher or teacher.role != 'teacher':
        return jsonify({'success': False, 'message': '权限不足'})

    # 获取当前教师已有的学生
    assigned_student_ids = [rel.student_id for rel in teacher.teacher_relationships]

    # 获取所有未分配给当前教师的学生
    all_students = User.query.filter_by(role='student').all()
    unassigned_students = []

    for student in all_students:
        if student.id not in assigned_student_ids:
            teacher_count = len(student.student_relationships)
            unassigned_students.append({
                'username': student.username,
                'name': student.name,
                'color': student.color,
                'teacher_count': teacher_count
            })

    return jsonify({'success': True, 'students': unassigned_students})


@app.route('/assign_student', methods=['POST'])
def assign_student():
    """教师将学生加入班级"""
    if 'username' not in session:
        return jsonify({'success': False, 'message': '未登录'})

    teacher = User.query.filter_by(username=session['username']).first()
    if not teacher or teacher.role != 'teacher':
        return jsonify({'success': False, 'message': '权限不足'})

    student_username = request.json.get('student_username')
    student = User.query.filter_by(username=student_username).first()

    if not student or student.role != 'student':
        return jsonify({'success': False, 'message': '学生不存在'})

    # 检查是否已经存在关系
    existing = TeacherStudent.query.filter_by(
        teacher_id=teacher.id,
        student_id=student.id
    ).first()

    if existing:
        return jsonify({'success': False, 'message': '学生已在班级中'})

    # 添加到学生的教师列表
    relationship = TeacherStudent(
        teacher_id=teacher.id,
        student_id=student.id
    )
    db.session.add(relationship)
    db.session.commit()

    return jsonify({'success': True})


@app.route('/remove_student', methods=['POST'])
def remove_student():
    """教师将学生移出班级"""
    if 'username' not in session:
        return jsonify({'success': False, 'message': '未登录'})

    teacher = User.query.filter_by(username=session['username']).first()
    if not teacher or teacher.role != 'teacher':
        return jsonify({'success': False, 'message': '权限不足'})

    student_username = request.json.get('student_username')
    student = User.query.filter_by(username=student_username).first()

    if student and student.role == 'student':
        relationship = TeacherStudent.query.filter_by(
            teacher_id=teacher.id,
            student_id=student.id
        ).first()

        if relationship:
            db.session.delete(relationship)
            db.session.commit()

    return jsonify({'success': True})


@app.route('/update_schedule_settings', methods=['POST'])
def update_schedule_settings():
    """教师更新课表设置"""
    if 'username' not in session:
        return jsonify({'success': False, 'message': '未登录'})

    teacher = User.query.filter_by(username=session['username']).first()
    if not teacher or teacher.role != 'teacher':
        return jsonify({'success': False, 'message': '权限不足'})

    settings = request.json

    # 验证设置
    required_fields = ['start_time', 'end_time', 'interval']
    for field in required_fields:
        if field not in settings:
            return jsonify({'success': False, 'message': f'缺少必要字段: {field}'})

    # 更新设置
    teacher.schedule_settings = settings
    db.session.commit()

    # 重新生成课表
    init_schedule(teacher.username)

    return jsonify({'success': True})


@app.route('/update_session', methods=['POST'])
def update_session():
    """更新会话数据"""
    if 'username' not in session:
        return jsonify({'success': False, 'message': '未登录'})

    current_teacher = request.json.get('current_teacher')
    if current_teacher:
        session['current_teacher'] = current_teacher

    return jsonify({'success': True})


# ================== Socket.IO事件处理 ==================

@socketio.on('connect')
def handle_connect():
    """用户连接"""
    if 'username' in session:
        username = session['username']
        role = session['role']

        # 存储连接信息
        connected_user = ConnectedUser(
            username=username,
            sid=request.sid
        )
        db.session.add(connected_user)
        db.session.commit()

        # 加入相应的房间
        if role == 'teacher':
            join_room(f'teacher_{username}')
        elif role == 'student':
            # 学生加入所有绑定教师的房间
            user = User.query.filter_by(username=username).first()
            if user:
                for rel in user.student_relationships:
                    join_room(f'teacher_{rel.teacher.username}')
        elif role == 'admin':
            # 管理员加入所有教师的房间
            teachers = User.query.filter_by(role='teacher').all()
            for teacher in teachers:
                join_room(f'teacher_{teacher.username}')

        join_room('general')
        emit('user_connected', {'username': username, 'role': role},
             broadcast=True, room='general')


@socketio.on('select_cell')
def handle_select_cell(data):
    """选择时间单元格"""
    if 'username' not in session:
        return

    username = session['username']
    role = session['role']
    teacher_id = data.get('teacher_id')
    day = data.get('day')
    time_slot = data.get('time_slot')

    # 确定操作哪个教师的课表
    if role == 'teacher':
        teacher_id = username
    elif role == 'student':
        if 'current_teacher' in session:
            teacher_id = session['current_teacher']
        else:
            emit('cell_error', {'message': '未选择教师'})
            return
    elif role == 'admin':
        # 管理员需要指定教师ID
        if not teacher_id:
            emit('cell_error', {'message': '请指定教师'})
            return

    teacher = User.query.filter_by(username=teacher_id).first()
    if not teacher:
        emit('cell_error', {'message': '教师不存在'})
        return

    # 获取或创建单元格
    cell = ScheduleCell.query.filter_by(
        teacher_id=teacher.id,
        day=day,
        time_slot=time_slot
    ).first()

    if not cell:
        # 创建新单元格
        settings = get_or_create_default_settings(teacher_id)
        start_time = time_slot.split('-')[0]
        is_unavailable, label = is_time_in_unavailable(start_time, settings.get('unavailable_times', []))

        cell = ScheduleCell(
            teacher_id=teacher.id,
            day=day,
            time_slot=time_slot,
            unavailable=is_unavailable,
            unavailable_label=label if is_unavailable else ""
        )
        db.session.add(cell)
        db.session.commit()

    # 检查是否是不可选时间段
    if cell.unavailable:
        emit('cell_error', {'message': f'该时间段不可选择: {cell.unavailable_label}'})
        return

    current_user = User.query.filter_by(username=username).first()
    if not current_user:
        emit('cell_error', {'message': '用户不存在'})
        return

    if role == 'admin':
        # 管理员可以清除任何人的选择
        cell.user_id = None
        cell.color = None
        action = "unselected"
    elif cell.user_id == current_user.id:
        # 取消选择
        cell.user_id = None
        cell.color = None
        action = "unselected"
    elif not cell.user_id:
        # 检查学生是否有权限选择该教师的课表
        if role == 'student':
            user = User.query.filter_by(username=username).first()
            if user:
                is_authorized = False
                for rel in user.student_relationships:
                    if rel.teacher.username == teacher_id:
                        is_authorized = True
                        break

                if not is_authorized:
                    emit('cell_error', {'message': '您无权选择此教师的课表'})
                    return

        # 选择空单元格
        cell.user_id = current_user.id
        cell.color = current_user.color
        action = "selected"
    else:
        # 单元格已被占用
        emit('cell_error', {'message': '该时间段已被占用'})
        return

    db.session.commit()

    # 广播更新给相应房间的用户
    emit('cell_updated', {
        'teacher_id': teacher_id,
        'day': day,
        'time_slot': time_slot,
        'user': current_user.username if cell.user_id else "",
        'name': current_user.name if cell.user_id else "",
        'color': current_user.color if cell.user_id else "",
        'action': action,
        'username': username
    }, broadcast=True, room=f'teacher_{teacher_id}')


@socketio.on('disconnect')
def handle_disconnect():
    """用户断开连接"""
    # 从数据库中移除连接记录
    ConnectedUser.query.filter_by(sid=request.sid).delete()
    db.session.commit()

    # 查找对应的用户名
    connected_user = ConnectedUser.query.filter_by(sid=request.sid).first()
    if connected_user:
        emit('user_disconnected', {'username': connected_user.username},
             broadcast=True, room='general')


# ================== 应用初始化 ==================

@app.before_first_request
def initialize_database():
    """初始化数据库"""
    db.create_all()
    create_default_users()


if __name__ == '__main__':
    # 在Railway上，PORT环境变量由平台提供
    port = int(os.environ.get('PORT', 5000))

    # 初始化数据库
    with app.app_context():
        db.create_all()
        create_default_users()

    # 启动应用
    socketio.run(app,
                 host='0.0.0.0',
                 port=port,
                 debug=False,
                 allow_unsafe_werkzeug=True)