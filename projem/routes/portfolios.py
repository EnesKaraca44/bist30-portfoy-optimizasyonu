"""Kullanıcı portföyleri (kaydet/listele/sil), yarışma portföyü ve liderlik tablosu."""
import sqlite3

from flask import request, jsonify, render_template, redirect, url_for
from flask_login import login_required, current_user

from config import BIST30_TICKERS
from routes._common import DB_NAME


def register_routes(app):
    # --- PORTFÖY API ROUTE'LARI ---

    @app.route('/api/portfolios', methods=['GET'])
    @login_required
    def get_portfolios():
        """Kullanıcının kayıtlı portföylerini getir"""
        from auth import get_user_portfolios
        portfolios = get_user_portfolios(current_user.id)
        return jsonify({'success': True, 'portfolios': portfolios})


    @app.route('/api/portfolios', methods=['POST'])
    @login_required
    def save_portfolio_api():
        """Yeni portföy kaydet"""
        from auth import save_portfolio
        data = request.json
    
        portfolio_name = data.get('name', 'Portföyüm')
        weights = data.get('weights', {})
    
        if not weights:
            return jsonify({'success': False, 'error': 'Portföy ağırlıkları boş olamaz'}), 400
    
        portfolio_id = save_portfolio(current_user.id, portfolio_name, weights)
        return jsonify({'success': True, 'portfolio_id': portfolio_id, 'message': 'Portföy kaydedildi!'})


    @app.route('/api/portfolios/<int:portfolio_id>', methods=['DELETE'])
    @login_required
    def delete_portfolio_api(portfolio_id):
        """Portföyü sil"""
        from auth import delete_portfolio
        deleted = delete_portfolio(current_user.id, portfolio_id)
    
        if deleted:
            return jsonify({'success': True, 'message': 'Portföy silindi'})
        else:
            return jsonify({'success': False, 'error': 'Portföy bulunamadı'}), 404


    @app.route('/api/portfolios/<int:portfolio_id>', methods=['GET'])
    @login_required
    def get_portfolio_detail(portfolio_id):
        """Belirli bir portföyün detaylarını getir"""
        from auth import get_portfolio_by_id
        portfolio = get_portfolio_by_id(current_user.id, portfolio_id)
    
        if portfolio:
            return jsonify({'success': True, 'portfolio': portfolio})
        else:
            return jsonify({'success': False, 'error': 'Portföy bulunamadı'}), 404

    @app.route('/create_portfolio', methods=['GET', 'POST'])
    @login_required
    def create_portfolio():
        """Kullanıcının yarışma için kendi 5 hisselik portföyünü oluşturma ekranı"""
        if request.method == 'POST':
            stock1 = request.form.get('stock1')
            stock2 = request.form.get('stock2')
            stock3 = request.form.get('stock3')
            stock4 = request.form.get('stock4')
            stock5 = request.form.get('stock5')
        
            weight1 = request.form.get('weight1', 20)
            weight2 = request.form.get('weight2', 20)
            weight3 = request.form.get('weight3', 20)
            weight4 = request.form.get('weight4', 20)
            weight5 = request.form.get('weight5', 20)
        
            tickers = [stock1, stock2, stock3, stock4, stock5]
        
            # Seçimlerin benzersizliğini ve boş olmadığını kontrol et
            if not all(tickers) or len(set(tickers)) != 5:
                return render_template('create_portfolio.html', 
                                       error='Lütfen BIST30 listesinden birbirinden farklı 5 hisse seçin.', 
                                       bist30=BIST30_TICKERS)
        
            try:
                raw_weights = [float(weight1), float(weight2), float(weight3), float(weight4), float(weight5)]
            except ValueError:
                return render_template('create_portfolio.html', 
                                       error='Geçersiz ağırlık değeri girdiniz.', 
                                       bist30=BIST30_TICKERS)
            
            total_weight = sum(raw_weights)
            if abs(total_weight - 100) > 1: # İzin verilen küçük sapma
                return render_template('create_portfolio.html', 
                                       error='Ağırlıkların toplamı %100 olmalıdır.', 
                                       bist30=BIST30_TICKERS)
        
            # Her hissenin ağırlığı (%100 -> 1.0 sistemine normalize ediliyor)
            weights = {tickers[i]: raw_weights[i] / total_weight for i in range(5)}
        
            # Check if saved portfolio for this week already exists and update it if so, otherwise just create new
            # save_portfolio handles updates and inserts behind scenes?
            from auth import save_portfolio
            save_portfolio(current_user.id, "Haftalık Yarışma Portföyü", weights)
        
            return redirect(url_for('leaderboard'))
        
        return render_template('create_portfolio.html', bist30=BIST30_TICKERS)


    @app.route('/leaderboard')
    def leaderboard():
        """Kullanıcı vs Yapay Zeka Sıralaması"""
        conn = sqlite3.connect(DB_NAME)
        c = conn.cursor()
        # En son haftanın sonuçlarını al
        c.execute('''
            SELECT u.email, l.user_return, l.ai_return, l.is_winner, l.week_end_date
            FROM leaderboard l
            JOIN users u ON l.user_id = u.id
            ORDER BY l.week_end_date DESC, l.user_return DESC
            LIMIT 50
        ''')
        results = c.fetchall()
        conn.close()
    
        leaderboard_data = []
        ai_return = None
        week_end_date = None
    
        for row in results:
            email, u_ret, a_ret, is_win, w_date = row
            username = email.split('@')[0]  # Emailin ilk kısmını kullanıcı adı olarak göster
        
            if ai_return is None:
                ai_return = a_ret * 100 if a_ret else 0
                week_end_date = w_date
            
            leaderboard_data.append({
                'username': username,
                'return': u_ret * 100,
                'is_winner': is_win
            })
        
        if ai_return is None:
            ai_return = 0
        
        return render_template('leaderboard.html', 
                              leaderboard=leaderboard_data, 
                              ai_return=ai_return, 
                              week_end_date=week_end_date)
